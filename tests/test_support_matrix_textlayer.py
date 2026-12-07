"""The text layer over a composed run that carries kept features (#19).

The searchable derivative has to keep the run's PDF apart from the invisible text it adds:
the outline, annotation references, and form fields that a composition keeps are checked
here. A rotation-only run gets no text layer; the text layer reads composed runs only.
"""

import io

import pikepdf
import pytest
from pikepdf import Dictionary, Name, String
from pydantic import ValidationError
from test_textlayer import independent, layer_profile

from corpus.scansim import Distortion, simulate
from corpus.testpack import build
from iceshelf_capture import limits
from iceshelf_capture.batch_compose import create_batch_plan
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.diagnostics import error_report
from iceshelf_capture.errors import IsolationError
from iceshelf_capture.execution import apply_plan
from iceshelf_capture.models_batch import Layout, LayoutOutput
from iceshelf_capture.planning import create_plan
from iceshelf_capture.recognition import recognize_pdf
from iceshelf_capture.status import run_status
from iceshelf_capture.textlayer_execution import apply_textlayer_plan
from iceshelf_capture.textlayer_planning import create_textlayer_plan
from iceshelf_capture.worker_protocol import WorkerRequest
from iceshelf_capture.worker_runner import run_worker, staged_batch_job
from tests.form_helpers import attach, widget
from tests.form_pdfium import read_form
from tests.support_matrix_helpers import with_annotation
from tests.test_support_matrix_removed import catalog_features

pytestmark = pytest.mark.tessdata


def scanned_page() -> bytes:
    """One scanned page with text, made like the page of tests/test_textlayer.py."""
    pack, _ = build()
    with pikepdf.open(io.BytesIO(pack)) as pdf:
        for index in reversed(range(len(pdf.pages))):
            if index != 4:
                del pdf.pages[index]
        data = io.BytesIO()
        pdf.save(data)
    return simulate(data.getvalue(), [Distortion()])


@pytest.fixture(scope="module")
def feature_layer(tmp_path_factory):
    root = tmp_path_factory.mktemp("matrix-layer")
    source = root / "source.pdf"
    with pikepdf.open(io.BytesIO(scanned_page())) as scan, pikepdf.Pdf.new() as pdf:
        for _ in range(3):
            pdf.pages.append(scan.pages[0])
        catalog_features(pdf)
        with pdf.open_outline() as outline:
            for index in range(3):
                outline.root.append(pikepdf.OutlineItem(f"Page {index + 1}", index))
        page = pdf.pages[1].obj
        for text in ("Original", "Reply", "Note", "Popup"):
            subtype = Name.Popup if text == "Popup" else Name.Text
            with_annotation(
                pdf,
                2,
                Dictionary(
                    Type=Name.Annot, Subtype=subtype, Rect=[20, 20, 40, 40], Contents=text, P=page
                ),
            )
        original, reply, note, popup = page.Annots
        reply.IRT = original
        note.Popup = popup
        popup.Parent = note
        field = widget(pdf, 3, T=String("synthetic"), FT=Name.Tx, V=String("kept"))
        attach(pdf, field)
        pdf.save(source)
    before = source.read_bytes()
    rotation = root / "rotation"
    apply_plan(create_plan(source, ((1, 90),)), source, rotation)
    run = root / "run"
    apply_batch_plan(
        create_batch_plan(
            [source],
            Layout(
                schema_version="layout/1", outputs=(LayoutOutput(pages=("1:1@90", "1:2", "1:3")),)
            ),
        ),
        [source],
        run,
    )
    profile = layer_profile()
    observation = root / "observation.json"
    observation.write_text(recognize_pdf(source, profile).model_dump_json())
    plan = create_textlayer_plan(run, [observation], profiles=(profile,))
    target = root / "layer"
    apply_textlayer_plan(plan, run, [observation], target)
    return source, before, run, plan, target, (rotation, observation, profile)


def test_a_rotation_only_run_gets_no_text_layer(feature_layer):
    """The text layer reads composed runs (manifest/3 to /5); a plan/1 run is refused."""
    rotation, observation, profile = feature_layer[5]
    assert run_status(rotation).state == "complete"
    before = {item: item.read_bytes() for item in rotation.rglob("*") if item.is_file()}
    with pytest.raises(ValidationError) as caught:
        create_textlayer_plan(rotation, [observation], profiles=(profile,))
    report = error_report(caught.value)
    assert (report.code, report.action) == ("SCHEMA_INVALID", "correct")
    assert {item: item.read_bytes() for item in rotation.rglob("*") if item.is_file()} == before


def test_the_derivative_keeps_the_catalog_of_the_run(feature_layer):
    """The composed run has already removed what composition removes; the rest stays."""
    _, _, run, _, target, _ = feature_layer
    with (
        pikepdf.open(run / "result-1.pdf") as before,
        pikepdf.open(target / "searchable-1.pdf") as after,
    ):
        assert set(before.Root.keys()) <= set(after.Root.keys())
        for key in ("/StructTreeRoot", "/MarkInfo", "/Names", "/AF", "/OpenAction", "/AA"):
            assert key not in before.Root and key not in after.Root
        assert "/Title" not in before.docinfo and "/Title" not in after.docinfo
        for key in ("/Lang", "/PageMode", "/PageLayout", "/ViewerPreferences"):
            assert key not in before.Root and key not in after.Root
        for key in ("/PageLabels", "/OutputIntents"):
            assert key not in before.Root and key not in after.Root
        for pdf in (before, after):
            with pdf.open_outline() as outline:
                assert [item.title for item in outline.root] == ["Page 1", "Page 2", "Page 3"]
                assert [pdf.pages.index(item.destination[0]) for item in outline.root] == [0, 1, 2]
                assert all(list(item.destination[1:]) == [Name.Fit] for item in outline.root)


def test_annotation_relationships(feature_layer):
    _, _, run, _, target, _ = feature_layer
    for path in (run / "result-1.pdf", target / "searchable-1.pdf"):
        with pikepdf.open(path) as pdf:
            annotations = pdf.pages[1].obj.Annots
            assert [str(a.Subtype) for a in annotations] == ["/Text", "/Text", "/Text", "/Popup"]
            assert [str(a.Contents) for a in annotations] == ["Original", "Reply", "Note", "Popup"]
            assert annotations[1].IRT.objgen == annotations[0].objgen
            assert annotations[2].Popup.objgen == annotations[3].objgen
            assert annotations[3].Parent.objgen == annotations[2].objgen
            assert all(a.P.objgen == pdf.pages[1].obj.objgen for a in annotations)


def test_form_preserved_with_pdfium(feature_layer):
    _, _, run, _, target, _ = feature_layer
    before = read_form(run / "result-1.pdf")
    assert read_form(target / "searchable-1.pdf") == before
    assert len(before[2]) == 1 and before[2][0][0:3:2] == ("synthetic", "kept")


def test_pixels_and_recognized_lines(feature_layer):
    _, _, run, plan, target, _ = feature_layer
    result = independent(run / "result-1.pdf", target / "searchable-1.pdf")
    for item, page in zip(result, plan.outputs[0].pages, strict=True):
        assert item["identical"]
        if page.decision == "add":
            assert page.lines and all(
                " ".join(line.text.split()) in " ".join(item["text"].split()) for line in page.lines
            )


def test_decisions(feature_layer):
    _, _, _, plan, _, _ = feature_layer
    assert [(p.decision, p.reason) for p in plan.outputs[0].pages] == [("add", "ocr")] * 3


def test_completion_and_source_integrity(feature_layer):
    source, before, run, _, target, _ = feature_layer
    assert source.read_bytes() == before
    assert run_status(run).state == run_status(target).state == "complete"


@pytest.mark.parametrize("key", [None, "/Outlines", "/AcroForm"])
def test_fresh_verification_rejects_removed_catalog_entry(feature_layer, key):
    """A saved copy passes; the same copy without one kept entry is OUTPUT_INVALID."""
    _, _, run, plan, target, _ = feature_layer
    source = (run / "result-1.pdf").read_bytes()
    with pikepdf.open(target / "searchable-1.pdf") as pdf:
        if key is not None:
            del pdf.Root[key]
        output = io.BytesIO()
        pdf.save(output)
    with staged_batch_job((source, output.getvalue()), 0) as (paths, _):
        request = WorkerRequest(
            operation="textlayer_verify",
            input_path=str(paths[0]),
            input_paths=tuple(map(str, paths)),
            layer_output=plan.outputs[0],
            font_sha256=plan.font_sha256,
        )
        if key is None:
            run_worker(request, mode=limits.DEFAULT_MODE, limits=limits.DEFAULT_LIMITS)
        else:
            with pytest.raises(IsolationError, match="OUTPUT_INVALID"):
                run_worker(request, mode=limits.DEFAULT_MODE, limits=limits.DEFAULT_LIMITS)
