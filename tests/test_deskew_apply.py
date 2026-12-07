"""Planned deskew execution: compose gates, apply, fresh verification, resume (#12)."""

import io
import json
import signal

import pikepdf
import pytest
from deskew_fixtures import center_block, corner_note, image_page, tiny_page
from resume_helpers import cli as resume_cli
from resume_helpers import snapshot

from corpus.scansim import Distortion, simulate
from corpus.testpack import build
from iceshelf_capture import deskew, limits
from iceshelf_capture.batch_compose import create_batch_plan, parse_layout
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.deskew import deskew_matrix, prefix_stream
from iceshelf_capture.errors import CaptureError, IsolationError
from iceshelf_capture.models_batch import LayoutOutputV2, LayoutV2
from iceshelf_capture.native_ops import content_streams, crop_box, page_digest
from iceshelf_capture.plan_io import parse_plan
from iceshelf_capture.publication import canonical_json, sha256
from iceshelf_capture.status import run_status
from iceshelf_capture.worker_protocol import WorkerRequest
from iceshelf_capture.worker_runner import run_worker, staged_batch_job

SKEW = 2.5


def sheet(number):
    pack, _ = build()
    with pikepdf.open(io.BytesIO(pack)) as pdf:
        for index in reversed(range(len(pdf.pages))):
            if index != number - 1:
                del pdf.pages[index]
        buffer = io.BytesIO()
        pdf.save(buffer)
    return buffer.getvalue()


def layout(degrees=SKEW, reference="1:1"):
    return LayoutV2(
        schema_version="layout/2",
        outputs=(LayoutOutputV2(pages=(f"{reference}~{degrees:.2f}",)),),
    )


def scan_bytes(**distortion):
    return simulate(sheet(5), [Distortion(skew_degrees=SKEW, **distortion)])


@pytest.fixture(scope="module")
def scan(tmp_path_factory):
    path = tmp_path_factory.mktemp("deskew") / "scan.pdf"
    path.write_bytes(scan_bytes())
    return path


@pytest.fixture(scope="module")
def composed(scan):
    return create_batch_plan([scan], layout())


def shifted_origin(data, origin=100000.0):
    """Move the page into a large-origin user space: boxes shifted, content translated.

    The shifted boxes keep integer coordinates: PDFium reports geometry in float32,
    and the text-layer planning compares the observed raster MediaBox with the run
    page's at 0.001 pt, which fractional coordinates cannot survive at this magnitude.
    """
    with pikepdf.open(io.BytesIO(data)) as pdf:
        page = pdf.pages[0]
        box = [float(value) for value in page.mediabox]
        width, height = round(box[2] - box[0]), round(box[3] - box[1])
        page.obj["/MediaBox"] = pikepdf.Array([origin, origin, origin + width, origin + height])
        page.obj["/CropBox"] = pikepdf.Array([origin, origin, origin + width, origin + height])
        page.obj["/Contents"] = pikepdf.Array(
            [
                pdf.make_stream(f"q 1 0 0 1 {origin:.4f} {origin:.4f} cm\n".encode()),
                *content_streams(page),
                pdf.make_stream(b"Q\n"),
            ]
        )
        buffer = io.BytesIO()
        pdf.save(buffer)
    return buffer.getvalue()


def test_large_origin_crop_box_renders_and_verifies(scan, tmp_path):
    # A CropBox origin near 1e5 amplifies any difference between the recorded and the
    # written matrix into rendered misplacement; the quantized-once matrix keeps the
    # truncation check, the manifest, the wrapper, and the spatial verification exact.
    path = tmp_path / "shifted.pdf"
    path.write_bytes(shifted_origin(scan.read_bytes()))
    plan = create_batch_plan([path], layout())
    out = tmp_path / "run"
    manifest = apply_batch_plan(plan, [path], out)
    record = manifest.outputs[0].pages[0].deskew
    assert record is not None
    with pikepdf.open(path) as source:
        bounds = crop_box(source.pages[0])
    assert bounds[0] == 100000.0 and bounds[1] == 100000.0
    assert record.matrix == deskew_matrix(SKEW, bounds)
    with pikepdf.open(out / "result-1.pdf") as derivative:
        assert content_streams(derivative.pages[0])[0].read_bytes() == prefix_stream(record.matrix)


def rotated_scan(scan, degrees):
    with pikepdf.open(io.BytesIO(scan.read_bytes())) as pdf:
        pdf.pages[0].rotate(degrees, relative=True)
        buffer = io.BytesIO()
        pdf.save(buffer)
    path = scan.with_name(f"scan-{degrees}.pdf")
    path.write_bytes(buffer.getvalue())
    return path


def test_compose_and_apply_publish_plan_and_manifest_4(scan, composed, tmp_path):
    plan = composed
    assert plan.schema_version == "plan/4"
    assert plan.outputs[0].pages[0].deskew_degrees == SKEW
    out = tmp_path / "run"
    manifest = apply_batch_plan(plan, [scan], out)
    assert manifest.schema_version == "manifest/4"
    occurrence = manifest.outputs[0].pages[0]
    record = occurrence.deskew
    assert record is not None and record.degrees == SKEW
    assert record.matrix == deskew_matrix(SKEW, crop_box_of_source(scan))
    assert run_status(out).state == "complete"
    receipt = json.loads((out / "COMPLETE").read_bytes())
    assert receipt["plan_digest"] == plan.plan_digest
    with pikepdf.open(out / "result-1.pdf") as derivative, pikepdf.open(scan) as source:
        streams = content_streams(derivative.pages[0])
        originals = content_streams(source.pages[0])
        assert len(streams) == len(originals) + 2
        prefix = streams[0].read_bytes()
        assert prefix == prefix_stream(record.matrix)
        assert streams[-1].read_bytes() == deskew.SUFFIX
        assert [s.read_bytes() for s in streams[1:-1]] == [s.read_bytes() for s in originals]
        assert sha256(prefix) == record.prefix_sha256
        assert sha256(deskew.SUFFIX) == record.suffix_sha256


def crop_box_of_source(scan):
    with pikepdf.open(scan) as pdf:
        return crop_box(pdf.pages[0])


def test_compose_rejects_native_pages(tmp_path):
    native = tmp_path / "native.pdf"
    native.write_bytes(sheet(5))
    with pytest.raises(CaptureError, match="1:1~2.50 rejected: .*scanned or hybrid"):
        create_batch_plan([native], layout())


def test_compose_rejects_unbalanced_programs(tmp_path):
    unbalanced = tmp_path / "unbalanced.pdf"
    with pikepdf.open(io.BytesIO(scan_bytes())) as pdf:
        content = pdf.pages[0].obj.Contents
        content.write(content.read_bytes().removesuffix(b" Q"))  # unmatched q
        buffer = io.BytesIO()
        pdf.save(buffer)
    unbalanced.write_bytes(buffer.getvalue())
    with pytest.raises(CaptureError, match="1:1~2.50 rejected: .*not balanced"):
        create_batch_plan([unbalanced], layout())


def test_compose_rejects_truncation(tmp_path):
    # A note on the raster corner needs about 6 % scaling to fit: beyond MIN_FIT_SCALE.
    margin = tmp_path / "margin.pdf"
    margin.write_bytes(image_page(lambda image: (center_block(image), corner_note(image))))
    with pytest.raises(CaptureError) as excinfo:
        create_batch_plan([margin], layout())
    message = str(excinfo.value)
    assert "1:1~2.50" in message and "CropBox" in message and "outside" in message
    assert not any(p.name.endswith(".pdf") for p in tmp_path.rglob("*") if p != margin)


def test_compose_fits_a_shifted_scan_instead_of_rejecting_it(tmp_path):
    # Foreground shifted toward the sheet edge used to be rejected; it is fitted now (#71).
    margin = tmp_path / "margin.pdf"
    margin.write_bytes(simulate(sheet(6), [Distortion(skew_degrees=SKEW, shift=(0.0, 20.0))]))
    plan = create_batch_plan([margin], layout())
    assert plan.schema_version == "plan/5"
    assert deskew.MIN_FIT_SCALE <= plan.outputs[0].pages[0].deskew_scale < 1.0


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_all_rotate_values_give_the_correct_visual_correction(scan, composed, tmp_path, rotation):
    rotated = rotated_scan(scan, rotation)
    plan = create_batch_plan([rotated], layout())
    out = tmp_path / f"run-{rotation}"
    manifest = apply_batch_plan(plan, [rotated], out)
    assert manifest.outputs[0].pages[0].rotation_after_clockwise == rotation
    import pypdfium2 as pdfium
    from PIL import Image, ImageChops

    source_doc = pdfium.PdfDocument(rotated.read_bytes())
    result_doc = pdfium.PdfDocument((out / "result-1.pdf").read_bytes())
    a = source_doc[0].render(scale=150 / 72, grayscale=True).to_pil().convert("L")
    b = result_doc[0].render(scale=150 / 72, grayscale=True).to_pil().convert("L")
    source_doc.close()
    result_doc.close()
    assert a.size == b.size

    def difference(angle):
        rotated_image = a.rotate(angle, resample=Image.Resampling.BICUBIC, fillcolor=255)
        histogram = ImageChops.difference(rotated_image, b).histogram()
        return sum(value * level for level, value in enumerate(histogram)) / (a.width * a.height)

    clockwise, unchanged, other = difference(-SKEW), difference(0.0), difference(SKEW)
    # The displayed content is turned clockwise by the deskew, whatever /Rotate is.
    assert clockwise < unchanged and clockwise < other


def tampered(data, change):
    with pikepdf.open(io.BytesIO(data)) as pdf:
        page = pdf.pages[0]
        streams = content_streams(page)
        bounds = crop_box(page)
        if change == "prefix":
            streams[0].write(prefix_stream(deskew_matrix(-SKEW, bounds)))
        elif change == "suffix":
            streams[-1].write(b"Q")
        elif change == "middle":
            streams[1].write(b" " + streams[1].read_bytes())
        elif change == "count":
            page.obj["/Contents"] = pikepdf.Array(streams[:-1])
        elif change == "cropbox":
            # Tightening the CropBox keeps P/S/middle streams unchanged and clips only
            # about 3% of the ink, far above the old global 95% share gate.
            page.obj["/CropBox"] = [30.0, 0.0, 595.2756, 841.8898]
        elif change == "rotate":
            page.obj["/Rotate"] = 90
        elif change == "whiten":
            # Whiten a note-sized region of the scanned image XObject: the content
            # streams stay untouched and the lost ink (~2%) stayed above the old
            # global share gate, so only the page binding and the mapped-foreground
            # comparison can catch it.
            from PIL import Image

            xobject = page.obj.Resources.XObject.Scan
            raster = Image.open(io.BytesIO(xobject.read_raw_bytes())).convert("L")
            width, height = raster.size
            center = None
            for y in range(0, height, 4):
                for x in range(0, width, 4):
                    if raster.getpixel((x, y)) >= 128:
                        continue
                    distance = (x - width / 2) ** 2 + (y - height / 2) ** 2
                    if center is None or distance < center[0]:
                        center = (distance, x, y)
            assert center is not None
            center = (center[1], center[2])
            raster.paste(255, (center[0] - 120, center[1] - 120, center[0] + 120, center[1] + 120))
            buffer = io.BytesIO()
            raster.save(buffer, "JPEG", quality=85)
            xobject.write(buffer.getvalue())
        buffer = io.BytesIO()
        pdf.save(buffer)
    return buffer.getvalue()


@pytest.mark.parametrize(
    "change", ["prefix", "suffix", "middle", "count", "cropbox", "rotate", "whiten"]
)
def test_deskew_verification_rejects_tampering(scan, composed, tmp_path, change):
    out = tmp_path / "run"
    apply_batch_plan(composed, [scan], out)
    data = tampered((out / "result-1.pdf").read_bytes(), change)
    mode = limits.DEFAULT_MODE
    with staged_batch_job((scan.read_bytes(), data), 0) as (paths, _):
        request = WorkerRequest(
            operation="deskew_verify",
            input_path=str(paths[0]),
            input_paths=tuple(map(str, paths)),
            batch_plan=composed,
            mode=mode,
        )
        with pytest.raises(IsolationError, match="OUTPUT_INVALID"):
            run_worker(request, mode=mode, limits=limits.DEFAULT_LIMITS)


def test_mapped_foreground_comparison():
    from PIL import Image

    from iceshelf_capture.geometry import RasterGeometry
    from iceshelf_capture.native_deskew import mapped_foreground_ok

    geometry = RasterGeometry(
        media_box=(0.0, 0.0, 100.0, 100.0),
        crop_box=(0.0, 0.0, 100.0, 100.0),
        rotation_clockwise=0,
        dpi=72.0,
        width_px=100,
        height_px=100,
    )
    bounds = (0.0, 0.0, 100.0, 100.0)
    identity = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)

    def mask():
        image = Image.new("L", (100, 100), 0)
        image.paste(255, (40, 40, 60, 60))
        return image

    source = mask()
    assert mapped_foreground_ok(source, geometry, source, geometry, identity, bounds)
    # A single antialiasing-level miss stays within the documented 1% share budget.
    almost = mask()
    almost.paste(0, (40, 40, 41, 41))
    assert mapped_foreground_ok(source, geometry, almost, geometry, identity, bounds)
    # A whitened note (a quarter of the ink) is a local hole the share gate missed.
    whitened = mask()
    whitened.paste(0, (40, 40, 50, 60))
    assert not mapped_foreground_ok(source, geometry, whitened, geometry, identity, bounds)
    # Source foreground mapped beyond the CropBox tolerance fails outright.
    moved = (1.0, 0.0, 0.0, 1.0, -50.0, 0.0)
    assert not mapped_foreground_ok(source, geometry, mask(), geometry, moved, bounds)
    # A blank page maps nothing and requires nothing.
    blank = Image.new("L", (100, 100), 0)
    assert mapped_foreground_ok(blank, geometry, blank, geometry, identity, bounds)


def test_resume_completes_an_interrupted_plan_4_run(scan, composed, tmp_path):
    plan_path = tmp_path / "plan.json"
    plan_path.write_text(composed.model_dump_json())
    out = tmp_path / "run"
    result = resume_cli(
        [scan], plan_path, out, fault="after-published-result-1.pdf", mode=limits.DEFAULT_MODE
    )
    assert result.returncode == -signal.SIGKILL, result.stderr
    assert not (out / "COMPLETE").exists()
    resumed = resume_cli([scan], plan_path, out, resume=True, mode=limits.DEFAULT_MODE)
    assert resumed.returncode == 0, resumed.stderr
    manifest = json.loads((out / "manifest.json").read_bytes())
    assert manifest["schema_version"] == "manifest/4"
    assert run_status(out).state == "complete"
    with pikepdf.open(out / "result-1.pdf") as derivative:
        assert derivative.pages[0].obj["/Rotate"] % 360 == 0
        assert content_streams(derivative.pages[0])[0].read_bytes() == prefix_stream(
            deskew_matrix(SKEW, crop_box(derivative.pages[0]))
        )


def test_plain_copy_after_a_deskewed_page_stays_unwrapped(scan, tmp_path):
    # pikepdf reuses an imported source page for later copies of it, so writing the
    # wrapper between appends would leak onto the plain copy; the digests must not.
    plan = create_batch_plan(
        [scan],
        LayoutV2(
            schema_version="layout/2",
            outputs=(LayoutOutputV2(pages=(f"1:1~{SKEW:.2f}", "1:1+copy")),),
        ),
    )
    out = tmp_path / "mixed"
    manifest = apply_batch_plan(plan, [scan], out)
    assert [page.deskew is not None for page in manifest.outputs[0].pages] == [True, False]
    with pikepdf.open(out / "result-1.pdf") as derivative, pikepdf.open(scan) as source:
        assert len(content_streams(derivative.pages[0])) == 3  # [P, original, S]
        assert len(content_streams(derivative.pages[1])) == 1  # the plain copy
        assert page_digest(derivative.pages[1]) == page_digest(source.pages[0])


def test_expected_digest_binds_the_wrapper(scan, composed, tmp_path):
    out = tmp_path / "run"
    apply_batch_plan(composed, [scan], out)
    with pikepdf.open(out / "result-1.pdf") as derivative, pikepdf.open(scan) as source:
        digest = page_digest(derivative.pages[0])
        assert digest != page_digest(source.pages[0])  # the wrapper changes the page digest
    # Tampering the middle stream breaks the parent's expected-digest comparison.
    data = tampered((out / "result-1.pdf").read_bytes(), "middle")
    from iceshelf_capture.resume import check_pdf
    from iceshelf_capture.worker_runner import inventory_snapshot_result

    checked = inventory_snapshot_result(data, mode=limits.DEFAULT_MODE, operation="verify")
    with pytest.raises(IsolationError, match="OUTPUT_INVALID"):
        check_pdf(checked, data, (0,), (digest,))


def interrupted_deskew(tmp_path, version, fault="after-published-result-1.pdf"):
    """An interrupted two-output deskew run with a torn journal tail (#7)."""
    source = tmp_path / "source.pdf"
    source.write_bytes(tiny_page(lambda image: center_block(image, size=20)))
    layout = parse_layout(
        b'{"schema_version":"layout/2","outputs":[{"pages":["1:1~1.00"]},{"pages":["1:1~-1.00+copy"]}]}'
    )
    plan = create_batch_plan([source], layout)
    if version == 5:
        raw = json.loads(plan.model_dump_json())
        raw["schema_version"] = "plan/5"
        for output in raw["outputs"]:
            for page in output["pages"]:
                page["deskew_scale"] = 0.99
        raw["plan_digest"] = sha256(
            canonical_json({key: value for key, value in raw.items() if key != "plan_digest"})
        )
        plan = parse_plan(canonical_json(raw))
    selected = tmp_path / "plan.json"
    selected.write_text(plan.model_dump_json())
    out = tmp_path / "out"
    stopped = resume_cli([source], selected, out, fault=fault)
    assert stopped.returncode == -signal.SIGKILL, stopped.stderr
    journal = out / ".spcap" / "journal.jsonl"
    with journal.open("ab") as stream:
        stream.write(b'{"event":')
    return source, selected, out, journal


@pytest.mark.parametrize("version", [4, 5])
def test_valid_deskew_resume_repairs_tail_and_preserves_published(tmp_path, version):
    """A valid resume still repairs the torn tail and republishes nothing."""
    source, selected, out, journal = interrupted_deskew(tmp_path, version)
    existing = out / "result-1.pdf"
    data = existing.read_bytes()
    inode = existing.stat().st_ino
    result = resume_cli([source], selected, out, resume=True)
    assert result.returncode == 0, result.stderr
    assert run_status(out).state == "complete"
    assert existing.read_bytes() == data and existing.stat().st_ino == inode
    assert journal.read_bytes().endswith(b"\n")


@pytest.mark.parametrize("version", [4, 5])
def test_corrupt_deskew_resource_is_rejected_without_cleanup(tmp_path, version):
    """A corrupt published deskew result fails with the workspace untouched (#7).

    The scan raster of the published result-1.pdf is replaced with non-decodable
    bytes and the journal hashes are updated to match, so only the fresh deskew
    resource verification can catch it. That verification must run before any
    recovery mutation: no tail repair, no cleanup, no re-publication.
    """
    source, selected, out, journal = interrupted_deskew(tmp_path, version)
    existing = out / "result-1.pdf"
    with pikepdf.open(existing) as pdf:
        scan = pdf.pages[0].obj.Resources.XObject.Scan
        scan.write(bytes([255]) * (int(scan.Width) * int(scan.Height)))
        buffer = io.BytesIO()
        pdf.save(buffer)
        data = buffer.getvalue()
    existing.write_bytes(data)
    records = [json.loads(line) for line in journal.read_bytes().split(b"\n")[:-1] if line]
    for record in records:
        if record.get("name") == "result-1.pdf":
            record["sha256"] = sha256(data)
            if record["event"] == "staged":
                record["size_bytes"] = len(data)
    journal.write_bytes(
        b"".join(canonical_json(record) + b"\n" for record in records) + b'{"event":'
    )
    before, identity = snapshot(out), identities(out)
    result = resume_cli([source], selected, out, resume=True)
    assert result.returncode != 0 and "OUTPUT_INVALID" in result.stderr, result.stderr
    assert not (out / "COMPLETE").exists()
    assert snapshot(out) == before
    assert identities(out) == identity


def identities(out):
    """Every entry's (device, inode): byte-identical replacements also count as changes."""
    return {str(p.relative_to(out)): (p.lstat().st_dev, p.lstat().st_ino) for p in out.rglob("*")}


@pytest.mark.parametrize("version", [4, 5])
def test_differing_published_metadata_is_rejected_without_cleanup(tmp_path, version):
    """Published plan/manifest metadata is compared before any recovery mutation (#7)."""
    source, selected, out, journal = interrupted_deskew(
        tmp_path, version, fault="after-published-manifest.json"
    )
    manifest = out / "manifest.json"
    data = canonical_json({**json.loads(manifest.read_bytes()), "engine_versions": {}}) + b"\n"
    manifest.write_bytes(data)
    records = [json.loads(line) for line in journal.read_bytes().split(b"\n")[:-1] if line]
    for record in records:
        if record.get("name") == "manifest.json":
            record["sha256"] = sha256(data)
            if record["event"] == "staged":
                record["size_bytes"] = len(data)
    journal.write_bytes(
        b"".join(canonical_json(record) + b"\n" for record in records) + b'{"event":'
    )
    (out / "result-2.pdf.tmp").write_bytes(b"leftover")
    before, identity = snapshot(out), identities(out)
    result = resume_cli([source], selected, out, resume=True)
    assert result.returncode != 0 and "metadata differs" in result.stderr, result.stderr
    assert not (out / "COMPLETE").exists()
    assert snapshot(out) == before
    assert identities(out) == identity
