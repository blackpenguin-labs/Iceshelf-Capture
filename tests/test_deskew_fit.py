"""Fit instead of reject: edge foreground is rotated and scaled into the CropBox (#71)."""

import io
import json

import pikepdf
import pytest
from deskew_fixtures import SKEW, center_block, corner_note, image_page
from PIL import Image
from pydantic import ValidationError
from test_deskew_apply import layout, scan_bytes, sheet

from corpus.scansim import Distortion, simulate
from iceshelf_capture import deskew, limits
from iceshelf_capture.batch_compose import create_batch_plan
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.batch_planning import digest_batch_plan
from iceshelf_capture.deskew import deskew_matrix, prefix_stream
from iceshelf_capture.errors import CaptureError, IsolationError
from iceshelf_capture.models_batch import (
    DeskewRecordV5,
    ManifestV4,
    ManifestV5,
    PlanV4,
    PlanV5,
)
from iceshelf_capture.native_ops import content_streams, crop_box
from iceshelf_capture.plan_io import parse_plan
from iceshelf_capture.status import run_status
from iceshelf_capture.worker_protocol import WorkerRequest
from iceshelf_capture.worker_runner import run_worker, staged_batch_job

DEGREES = 0.41


def edge_scan(*, skew=0.4, width_px=8):
    """A scanned page with a dark line on its left sheet edge (scanner shadow)."""
    data = simulate(sheet(5), [Distortion(skew_degrees=skew)])
    with pikepdf.open(io.BytesIO(data)) as pdf:
        xobject = pdf.pages[0].obj.Resources.XObject.Scan
        raster = Image.open(io.BytesIO(xobject.read_raw_bytes()))
        raster.load()
        raster.paste(0, (0, 0, width_px, raster.height))
        buffer = io.BytesIO()
        raster.save(buffer, "JPEG", quality=90)
        xobject.write(buffer.getvalue(), filter=pikepdf.Name.DCTDecode)
        out = io.BytesIO()
        pdf.save(out)
    return out.getvalue()


@pytest.fixture(scope="module")
def edge(tmp_path_factory):
    path = tmp_path_factory.mktemp("fit") / "edge.pdf"
    path.write_bytes(edge_scan())
    return path


@pytest.fixture(scope="module")
def fitted(edge):
    return create_batch_plan([edge], layout(DEGREES))


@pytest.fixture(scope="module")
def run(edge, fitted, tmp_path_factory):
    out = tmp_path_factory.mktemp("fit-run") / "run"
    return out, apply_batch_plan(fitted, [edge], out)


def pure_rotation_plan(plan):
    """The same composition as a plan/4: no scale, as compose emitted before the fit."""
    data = plan.model_dump()
    data["schema_version"] = "plan/4"
    for output in data["outputs"]:
        for page in output["pages"]:
            page.pop("deskew_scale")
    draft = PlanV4.model_validate({**data, "plan_digest": "0" * 64})
    return PlanV4.model_validate({**data, "plan_digest": digest_batch_plan(draft)})


def rescaled_plan(plan, scale):
    data = plan.model_dump()
    data["outputs"][0]["pages"][0]["deskew_scale"] = scale
    draft = PlanV5.model_validate({**data, "plan_digest": "0" * 64})
    return PlanV5.model_validate({**data, "plan_digest": digest_batch_plan(draft)})


def test_edge_foreground_is_fitted_into_a_plan_5(fitted):
    assert fitted.schema_version == "plan/5"
    occurrence = fitted.outputs[0].pages[0]
    assert occurrence.deskew_degrees == DEGREES
    assert 0.98 <= occurrence.deskew_scale < 1.0
    assert occurrence.deskew_scale == round(occurrence.deskew_scale, deskew.SCALE_DECIMALS)
    assert parse_plan(fitted.model_dump_json().encode()) == fitted


def test_historical_floor_keeps_the_stored_version_5_bounds(edge, fitted, tmp_path):
    plan = create_batch_plan([edge], layout(DEGREES), min_fit_scale=0.98)
    assert plan.model_dump_json() == fitted.model_dump_json()
    out = tmp_path / "run"
    apply_batch_plan(plan, [edge], out)
    assert parse_plan((out / "plan.json").read_bytes()) == plan
    raw = (out / "manifest.json").read_bytes()
    manifest = ManifestV5.model_validate_json(raw)
    assert manifest.outputs[0].pages[0].deskew.scale == plan.outputs[0].pages[0].deskew_scale
    assert run_status(out).state == "complete"

    changed = json.loads(raw)
    changed["outputs"][0]["pages"][0]["deskew"]["scale"] = 0.96
    with pytest.raises(ValidationError) as caught:
        ManifestV5.model_validate_json(json.dumps(changed))
    assert caught.value.errors()[0]["loc"] == ("outputs", 0, "pages", 0, "deskew", "scale")


def test_the_pure_rotation_plan_of_the_same_page_is_still_rejected_by_apply(edge, fitted, tmp_path):
    with pytest.raises(CaptureError, match="Plan deskew rejected.*pt outside the CropBox"):
        apply_batch_plan(pure_rotation_plan(fitted), [edge], tmp_path / "run")


def test_fitted_page_applies_as_manifest_5_with_the_written_matrix(edge, fitted, run):
    out, manifest = run
    assert isinstance(manifest, ManifestV5) and manifest.schema_version == "manifest/5"
    record = manifest.outputs[0].pages[0].deskew
    scale = fitted.outputs[0].pages[0].deskew_scale
    assert isinstance(record, DeskewRecordV5) and record.scale == scale
    with pikepdf.open(edge) as source, pikepdf.open(out / "result-1.pdf") as derivative:
        bounds = crop_box(source.pages[0])
        assert record.matrix == deskew_matrix(DEGREES, bounds, scale)
        # Lossless and size-preserving: one P/S wrapper, boxes untouched, nothing enlarged.
        streams = content_streams(derivative.pages[0])
        assert streams[0].read_bytes() == prefix_stream(record.matrix)
        assert streams[-1].read_bytes() == deskew.SUFFIX
        assert [s.read_bytes() for s in streams[1:-1]] == [
            s.read_bytes() for s in content_streams(source.pages[0])
        ]
        for box in ("mediabox", "cropbox"):
            assert [float(v) for v in getattr(derivative.pages[0], box)] == [
                float(v) for v in getattr(source.pages[0], box)
            ]
    assert run_status(out).state == "complete"
    on_disk = json.loads((out / "manifest.json").read_bytes())
    assert on_disk["schema_version"] == "manifest/5"
    assert on_disk["outputs"][0]["pages"][0]["deskew"]["scale"] == scale
    assert json.loads((out / "plan.json").read_bytes())["schema_version"] == "plan/5"


def verify_request(edge, derivative, plan):
    paths = staged_batch_job((edge.read_bytes(), derivative), 0)
    return paths, lambda staged: WorkerRequest(
        operation="deskew_verify",
        input_path=str(staged[0]),
        input_paths=tuple(map(str, staged)),
        batch_plan=plan,
        mode=limits.DEFAULT_MODE,
    )


def run_verify(edge, derivative, plan):
    context, build = verify_request(edge, derivative, plan)
    with context as (staged, _):
        return run_worker(build(staged), mode=limits.DEFAULT_MODE, limits=limits.DEFAULT_LIMITS)


def test_fresh_verification_accepts_the_fitted_output(edge, fitted, run):
    out, _ = run
    run_verify(edge, (out / "result-1.pdf").read_bytes(), fitted)


@pytest.mark.parametrize("delta", [-0.004, 0.0034])
def test_verification_rejects_a_scale_the_output_was_not_written_with(edge, fitted, run, delta):
    out, _ = run
    other = round(fitted.outputs[0].pages[0].deskew_scale + delta, 4)
    with pytest.raises(IsolationError, match="OUTPUT_INVALID"):
        run_verify(edge, (out / "result-1.pdf").read_bytes(), rescaled_plan(fitted, other))


def test_apply_rejects_a_bound_scale_that_does_not_fit(edge, fitted, tmp_path):
    # An edited plan whose digest was recomputed still has to fit the actual page.
    too_large = rescaled_plan(fitted, 0.9999)
    with pytest.raises(CaptureError, match="Plan deskew rejected.*outside the CropBox"):
        apply_batch_plan(too_large, [edge], tmp_path / "run")


def test_a_stale_scale_without_a_new_digest_is_rejected(fitted):
    text = fitted.model_dump_json().replace(
        f'"deskew_scale":{fitted.outputs[0].pages[0].deskew_scale}', '"deskew_scale":0.98'
    )
    assert text != fitted.model_dump_json()
    with pytest.raises(CaptureError, match="digest mismatch"):
        parse_plan(text.encode())


def test_provenance_rejects_a_record_with_a_different_scale(edge, fitted, run):
    out, manifest = run
    record = manifest.outputs[0].pages[0].deskew
    forged = DeskewRecordV5(**{**record.model_dump(), "scale": 0.99})
    data = (out / "result-1.pdf").read_bytes()
    with staged_batch_job((data,), 0) as (staged, _):
        request = WorkerRequest(
            operation="deskew_provenance",
            input_path=str(staged[0]),
            input_paths=tuple(map(str, staged)),
            batch_plan=fitted,
            deskew_records=(forged,),
            mode=limits.DEFAULT_MODE,
        )
        with pytest.raises(IsolationError, match="OUTPUT_INVALID"):
            run_worker(request, mode=limits.DEFAULT_MODE, limits=limits.DEFAULT_LIMITS)
        genuine = request.model_copy(update={"deskew_records": (record,)})
        run_worker(genuine, mode=limits.DEFAULT_MODE, limits=limits.DEFAULT_LIMITS)


def test_page_needing_more_than_two_percent_stays_rejected(tmp_path):
    path = tmp_path / "corner.pdf"
    path.write_bytes(image_page(lambda image: (center_block(image), corner_note(image))))
    with pytest.raises(CaptureError) as excinfo:
        create_batch_plan([path], layout(SKEW), min_fit_scale=0.98)
    message = str(excinfo.value)
    assert "1:1~2.50" in message and "scaling it to 0.98" in message
    assert "pt outside the CropBox" in message


def test_pages_that_fit_without_scaling_keep_plan_4_and_manifest_4(tmp_path):
    path = tmp_path / "scan.pdf"
    path.write_bytes(scan_bytes())
    plan = create_batch_plan([path], layout())
    assert type(plan) is PlanV4 and plan.schema_version == "plan/4"
    dumped = plan.model_dump_json()
    assert "deskew_scale" not in dumped
    assert set(json.loads(dumped)["outputs"][0]["pages"][0]) == {
        "occurrence_id",
        "output_page_number",
        "source_page_id",
        "delta_clockwise",
        "is_copy",
        "deskew_degrees",
    }
    manifest = apply_batch_plan(plan, [path], tmp_path / "run")
    assert type(manifest) is ManifestV4 and manifest.schema_version == "manifest/4"
    on_disk = json.loads((tmp_path / "run" / "manifest.json").read_bytes())
    assert set(on_disk["outputs"][0]["pages"][0]["deskew"]) == {
        "degrees",
        "matrix",
        "prefix_sha256",
        "suffix_sha256",
    }
    with pikepdf.open(path) as source:
        bounds = crop_box(source.pages[0])
    assert manifest.outputs[0].pages[0].deskew.matrix == deskew_matrix(SKEW, bounds, 1.0)


def test_one_fitted_page_makes_the_whole_plan_5_with_unit_scales_elsewhere(edge, tmp_path):
    other = tmp_path / "scan.pdf"
    other.write_bytes(scan_bytes())
    from iceshelf_capture.models_batch import LayoutOutputV2, LayoutV2

    plan = create_batch_plan(
        [edge, other],
        LayoutV2(
            schema_version="layout/2",
            outputs=(LayoutOutputV2(pages=(f"1:1~{DEGREES}", "2:1~2.50", "2:1+copy")),),
        ),
    )
    assert plan.schema_version == "plan/5"
    assert [p.deskew_scale == 1.0 for p in plan.outputs[0].pages] == [False, True, True]
    manifest = apply_batch_plan(plan, [edge, other], tmp_path / "run")
    records = [p.deskew for p in manifest.outputs[0].pages]
    assert [r.scale if r else None for r in records] == [
        plan.outputs[0].pages[0].deskew_scale,
        1.0,
        None,
    ]


def test_cli_apply_accepts_a_plan_5(edge, fitted, tmp_path):
    from typer.testing import CliRunner

    from iceshelf_capture.cli import app

    plan_file = tmp_path / "plan.json"
    plan_file.write_text(fitted.model_dump_json())
    out = tmp_path / "run"
    result = CliRunner().invoke(
        app,
        ["apply", str(plan_file), "--input", str(edge), "--output-dir", str(out)],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["plan_digest"] == fitted.plan_digest
    assert json.loads((out / "manifest.json").read_bytes())["schema_version"] == "manifest/5"
