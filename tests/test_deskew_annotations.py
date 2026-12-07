"""Fail closed rather than separating annotation hit areas from deskewed ink (#159)."""

import ctypes
import io

import pikepdf
import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c
import pytest
from deskew_fixtures import center_block, image_page
from typer.testing import CliRunner

from iceshelf_capture import limits
from iceshelf_capture.batch_compose import _plan_from_inventories, create_batch_plan
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.batch_planning import digest_batch_plan
from iceshelf_capture.cli import app
from iceshelf_capture.deskew import SUFFIX, deskew_matrix, prefix_stream
from iceshelf_capture.errors import CaptureError, DeskewRejectedError, IsolationError
from iceshelf_capture.models_batch import LayoutOutputV2, LayoutV2, PlanV5
from iceshelf_capture.native_deskew import _has_annotations
from iceshelf_capture.native_ops import content_streams, crop_box
from iceshelf_capture.status import run_status
from iceshelf_capture.worker_protocol import WorkerRequest
from iceshelf_capture.worker_runner import inventory_snapshot_result, run_worker, staged_batch_job


def layout(*pages):
    return LayoutV2(
        schema_version="layout/2", outputs=(LayoutOutputV2(pages=pages or ("1:1~2.50",)),)
    )


def annotated_source(tmp_path, variant):
    source = tmp_path / "source.pdf"
    with pikepdf.open(io.BytesIO(image_page(center_block))) as pdf:
        if variant == "dictionary":
            annots = pikepdf.Dictionary()
        elif variant == "integer":
            annots = 0
        elif variant == "string":
            annots = pikepdf.String("")
        elif variant == "bad_entry":
            annots = pikepdf.Array([7])
        else:
            annots = pikepdf.Array(
                [
                    pikepdf.Dictionary(
                        Subtype=pikepdf.Name("/" + variant),
                        Rect=[100, 150, 120, 170],
                        Border=[0, 0, 0],
                        A=pikepdf.Dictionary(S=pikepdf.Name.URI, URI="https://example.invalid/"),
                    )
                ]
            )
        # qpdf removes a non-array /Annots when saving. Write a same-length raw
        # replacement after serialization so the synthetic malformed input retains it.
        malformed = variant in ("dictionary", "integer", "string")
        pdf.pages[0].obj.Annots = pikepdf.Array([7]) if malformed else annots
        buffer = io.BytesIO()
        pdf.save(buffer)
    data = buffer.getvalue()
    if malformed:
        token = b"/Annots [ 7 ]"
        replacement = {"dictionary": b"<<>>", "integer": b"0", "string": b"()"}[variant]
        assert data.count(token) == 1
        data = data.replace(token, (b"/Annots " + replacement).ljust(len(token)))
    # Check the actual page dictionary before qpdf's page normalization. Default
    # pikepdf.open and even .pages access remove a non-array /Annots with a warning.
    with pikepdf.open(
        io.BytesIO(data), inherit_page_attributes=False, attempt_recovery=False
    ) as pdf:
        page_obj = pdf.Root.Pages.Kids[0]
        assert "/Annots" in page_obj
        expected_type = {"dictionary": pikepdf.Dictionary, "integer": int, "string": pikepdf.String}
        assert isinstance(page_obj.Annots, expected_type.get(variant, pikepdf.Array))
        assert not pdf.get_warnings()
    source.write_bytes(data)
    return source


def rebound_plan(source, selected, version):
    inventory = inventory_snapshot_result(source.read_bytes(), mode=limits.DEFAULT_MODE).inventory
    plan = _plan_from_inventories([inventory], selected)
    if version == 5:
        data = plan.model_dump()
        data["schema_version"] = "plan/5"
        for output in data["outputs"]:
            for page in output["pages"]:
                page["deskew_scale"] = 0.99 if page["deskew_degrees"] else 1.0
        plan = PlanV5.model_validate({**data, "plan_digest": "0" * 64})
        plan = plan.model_copy(update={"plan_digest": digest_batch_plan(plan)})
    return plan


def checked_source(source):
    data = source.read_bytes()
    inventory = inventory_snapshot_result(data, mode=limits.DEFAULT_MODE).inventory
    plan = _plan_from_inventories([inventory], layout())
    with staged_batch_job((data,), 0) as (paths, _):
        response = run_worker(
            WorkerRequest(
                operation="deskew_check",
                input_path=str(paths[0]),
                input_paths=tuple(map(str, paths)),
                expected_inventories=(inventory,),
                batch_plan=plan,
                fit_scale=True,
                mode=limits.DEFAULT_MODE,
            ),
            mode=limits.DEFAULT_MODE,
            limits=limits.DEFAULT_LIMITS,
        )
    return response.result


@pytest.mark.parametrize(
    "variant", ["Link", "Text", "Stamp", "Unknown", "dictionary", "integer", "string", "bad_entry"]
)
@pytest.mark.parametrize("operation", ["compose", "apply4", "apply5"])
def test_annotations_rejected(tmp_path, variant, operation):
    source = annotated_source(tmp_path, variant)
    before = source.read_bytes()
    output = tmp_path / "run"
    malformed = variant == "bad_entry"
    if operation == "compose":
        with pytest.raises(CaptureError) as caught:
            create_batch_plan([source], layout())
        if malformed:
            assert "reply unsupported target" in str(caught.value)
        else:
            assert isinstance(caught.value, DeskewRejectedError)
            assert [item.reason for item in caught.value.rejected] == ["annotations"]
    else:
        plan = rebound_plan(source, layout(), int(operation[-1]))
        with pytest.raises(
            CaptureError, match="reply unsupported target" if malformed else "annotations"
        ):
            apply_batch_plan(plan, [source], output)
    # Malformed annotation references may hit the earlier reference gate. Independently
    # prove the deskew worker rejects them too, before classification or fitting.
    result = checked_source(source)
    assert [(page.accepted, page.reason) for page in result.pages] == [(False, "annotations")]
    assert not (output / "COMPLETE").exists()
    assert source.read_bytes() == before


def test_annotation_rejection_fallback(tmp_path):
    source = annotated_source(tmp_path, "Link")
    selected = LayoutV2(
        schema_version="layout/2",
        outputs=(
            LayoutOutputV2(pages=("1:1", "1:1@90~2.50+copy")),
            LayoutOutputV2(pages=("1:1@180~-1.00+copy",)),
        ),
    )
    with pytest.raises(DeskewRejectedError) as caught:
        create_batch_plan([source], selected)
    rejected = caught.value.rejected
    assert [(r.output_index, r.page_index, r.reason) for r in rejected] == [
        (1, 2, "annotations"),
        (2, 1, "annotations"),
    ]
    assert [r.reference for r in rejected] == ["1:1@90~2.50+copy", "1:1@180~-1.00+copy"]
    selected_file = tmp_path / "layout.json"
    selected_file.write_text(selected.model_dump_json())
    result = CliRunner().invoke(
        app,
        [
            "plan",
            "compose",
            "--input",
            str(source),
            "--layout",
            str(selected_file),
            "--output",
            str(tmp_path / "rejected.json"),
        ],
    )
    assert result.exit_code == 1, result.output
    assert "annotations" in result.output
    assert not (tmp_path / "rejected.json").exists()
    for version in (4, 5):
        plan = rebound_plan(source, selected, version)
        plan_file = tmp_path / f"plan-{version}.json"
        plan_file.write_text(plan.model_dump_json())
        out = tmp_path / f"rejected-{version}"
        result = CliRunner().invoke(
            app, ["apply", str(plan_file), "--input", str(source), "--output-dir", str(out)]
        )
        assert result.exit_code == 1, result.output
        assert "annotations" in result.output
        assert not (out / "COMPLETE").exists()
    # An adapter changes only the rejected occurrences, retaining rotation and copy.
    positions = {(r.output_index, r.page_index) for r in rejected}
    outputs = []
    for j, output in enumerate(selected.outputs, 1):
        pages = []
        for n, reference in enumerate(output.pages, 1):
            if (j, n) in positions:
                before, _, after = reference.partition("~")
                reference = before + ("+copy" if after.endswith("+copy") else "")
            pages.append(reference)
        outputs.append(LayoutOutputV2(pages=tuple(pages)))
    fallback = selected.model_copy(update={"outputs": tuple(outputs)})
    assert [o.pages for o in fallback.outputs] == [("1:1", "1:1@90+copy"), ("1:1@180+copy",)]
    plan = create_batch_plan([source], fallback)
    out = tmp_path / "fallback"
    manifest = apply_batch_plan(plan, [source], out)
    assert all(p.deskew is None for o in manifest.outputs for p in o.pages)
    assert run_status(out).state == "complete"


def marker_source(tmp_path, origin, rotation):
    source = tmp_path / "marker.pdf"
    with pikepdf.open(io.BytesIO(image_page(lambda image: None, page=(240, 320), dpi=72))) as pdf:
        page = pdf.pages[0]
        page.obj.CropBox = [origin[0], origin[1], 240, 320]
        page.obj.Rotate = rotation
        page.obj.Contents = pikepdf.Array(
            [*content_streams(page), pdf.make_stream(b"0 g 100 150 20 20 re f\n")]
        )
        page.obj.Annots = pikepdf.Array(
            [
                pikepdf.Dictionary(
                    Subtype=pikepdf.Name.Link,
                    Rect=[100, 150, 120, 170],
                    Border=[0, 0, 0],
                    A=pikepdf.Dictionary(S=pikepdf.Name.URI, URI="https://example.invalid/"),
                )
            ]
        )
        pdf.save(source)
    return source


def assert_marker_link(data, page_number=0):
    with pdfium.PdfDocument(data) as document:
        page = document[page_number]
        assert pdfium_c.FPDFLink_GetLinkAtPoint(page, 110, 160)
        assert not pdfium_c.FPDFLink_GetLinkAtPoint(page, 70, 200)
        bitmap = page.render(scale=2)
        try:
            image = bitmap.to_pil().convert("RGB")
            x, y = ctypes.c_int(), ctypes.c_int()
            assert pdfium_c.FPDF_PageToDevice(
                page,
                0,
                0,
                image.width,
                image.height,
                0,
                110,
                160,
                ctypes.byref(x),
                ctypes.byref(y),
            )
            assert max(image.getpixel((x.value, y.value))) < 30
            assert pdfium_c.FPDF_PageToDevice(
                page,
                0,
                0,
                image.width,
                image.height,
                0,
                70,
                200,
                ctypes.byref(x),
                ctypes.byref(y),
            )
            assert min(image.getpixel((x.value, y.value))) > 240
        finally:
            bitmap.close()
            page.close()


@pytest.mark.parametrize("origin", [(0, 0), (20, 30)])
@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
@pytest.mark.parametrize("fitted", [False, True])
def test_pdfium_marker_link_hits(tmp_path, origin, rotation, fitted):
    source = marker_source(tmp_path, origin, rotation)
    original = source.read_bytes()
    # A different unannotated occurrence may still deskew, including a plan/5
    # fitted matrix. The link page must remain untouched by that transformation.
    other = tmp_path / "scan.pdf"

    def fill(image):
        center_block(image, size=40)
        if fitted:
            image.paste(0, (0, 0, 2, image.height))  # Scanner shadow requires fitting.

    other.write_bytes(image_page(fill, page=(240, 320), dpi=72))
    selected = layout("1:1@90", "2:1~1.00")
    plan = create_batch_plan([source, other], selected)
    assert plan.schema_version == ("plan/5" if fitted else "plan/4")
    if fitted:
        assert 0.98 <= plan.outputs[0].pages[1].deskew_scale < 1.0
    out = tmp_path / "out"
    manifest = apply_batch_plan(plan, [source, other], out)
    assert manifest.outputs[0].pages[0].deskew is None
    assert manifest.outputs[0].pages[1].deskew is not None
    assert run_status(out).state == "complete"
    assert_marker_link(source.read_bytes())
    assert_marker_link((out / "result-1.pdf").read_bytes())
    assert source.read_bytes() == original


def test_hybrid_page_annotations_rejected(tmp_path):
    from iceshelf_capture.native_ocr import classify
    from iceshelf_capture.native_raster import resolve_boxes

    original = annotated_source(tmp_path, "Link")
    source = tmp_path / "hybrid.pdf"
    with pikepdf.open(original) as pdf:
        page = pdf.pages[0]
        page.obj.Resources.Font = pikepdf.Dictionary(
            F1=pikepdf.Dictionary(
                Type=pikepdf.Name.Font,
                Subtype=pikepdf.Name.Type1,
                BaseFont=pikepdf.Name.Helvetica,
            )
        )
        page.obj.Contents = pikepdf.Array(
            [*content_streams(page), pdf.make_stream(b"BT /F1 12 Tf 200 400 Td (Synthetic) Tj ET")]
        )
        pdf.save(source)
    data = source.read_bytes()
    with pdfium.PdfDocument(data) as document:
        assert classify(document, 1, boxes=resolve_boxes(data, (1,))[1])[0] == "hybrid"
    with pytest.raises(DeskewRejectedError) as caught:
        create_batch_plan([source], layout())
    assert [r.reason for r in caught.value.rejected] == ["annotations"]


@pytest.mark.parametrize("annots", [None, "empty"])
def test_unannotated_deskew_control(tmp_path, annots):
    source = tmp_path / "clean.pdf"
    with pikepdf.open(io.BytesIO(image_page(center_block))) as pdf:
        if annots == "empty":
            pdf.pages[0].obj.Annots = pikepdf.Array()
        pdf.save(source)
    assert not _has_annotations(pikepdf.Dictionary())
    assert not _has_annotations(pikepdf.Dictionary(Annots=pikepdf.Array()))
    for value in (0, pikepdf.Dictionary(), pikepdf.String("")):
        assert _has_annotations(pikepdf.Dictionary(Annots=value))
    plan = create_batch_plan([source], layout())
    out = tmp_path / "out"
    manifest = apply_batch_plan(plan, [source], out)
    assert manifest.outputs[0].pages[0].deskew is not None
    assert run_status(out).state == "complete"


def test_widget_restriction_retained(tmp_path):
    source = tmp_path / "widget.pdf"
    with pikepdf.open(io.BytesIO(image_page(center_block))) as pdf:
        page = pdf.pages[0]
        widget = pdf.make_indirect(
            pikepdf.Dictionary(
                Type=pikepdf.Name.Annot,
                Subtype=pikepdf.Name.Widget,
                FT=pikepdf.Name.Tx,
                T=pikepdf.String("Synthetic"),
                Rect=[100, 150, 120, 170],
                P=page.obj,
            )
        )
        page.obj.Annots = pikepdf.Array([widget])
        pdf.Root.AcroForm = pikepdf.Dictionary(Fields=pikepdf.Array([widget]))
        pdf.save(source)
    with pytest.raises(CaptureError, match="form fields and cannot be deskewed") as caught:
        create_batch_plan([source], layout())
    assert not isinstance(caught.value, DeskewRejectedError)
    for version in (4, 5):
        plan = rebound_plan(source, layout(), version)
        out = tmp_path / f"widget-{version}"
        with pytest.raises(CaptureError, match="form fields and cannot be deskewed"):
            apply_batch_plan(plan, [source], out)
        assert not (out / "COMPLETE").exists()


@pytest.mark.parametrize("variant", ["Link", "Unknown", "dictionary", "integer", "string"])
@pytest.mark.parametrize("version", [4, 5])
def test_verification_independently_rejects_annotated_sources(tmp_path, variant, version):
    source = annotated_source(tmp_path, variant)
    plan = rebound_plan(source, layout(), version)
    # Bypass check/apply: build the exact stream wrapper that the old verifier
    # accepted while leaving the annotation unchanged (or normalized away by qpdf).
    with pikepdf.open(source) as pdf:
        page = pdf.pages[0]
        scale = plan.outputs[0].pages[0].deskew_scale if version == 5 else 1.0
        prefix = prefix_stream(deskew_matrix(2.5, crop_box(page), scale))
        page.obj.Contents = pikepdf.Array(
            [pdf.make_stream(prefix), *content_streams(page), pdf.make_stream(SUFFIX)]
        )
        buffer = io.BytesIO()
        pdf.save(buffer)
    with staged_batch_job((source.read_bytes(), buffer.getvalue()), 0) as (paths, _):
        request = WorkerRequest(
            operation="deskew_verify",
            input_path=str(paths[0]),
            input_paths=tuple(map(str, paths)),
            batch_plan=plan,
            mode=limits.DEFAULT_MODE,
        )
        with pytest.raises(IsolationError, match="OUTPUT_INVALID"):
            run_worker(request, mode=limits.DEFAULT_MODE, limits=limits.DEFAULT_LIMITS)
