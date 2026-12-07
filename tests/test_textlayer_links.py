"""Cross-page destinations survive text layers without weakening loss detection."""

import io

import pikepdf
import pytest
from test_textlayer import independent, layer_profile, layer_run  # noqa: F401

from iceshelf_capture import limits
from iceshelf_capture.batch_compose import create_batch_plan
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.errors import IsolationError
from iceshelf_capture.models_batch import Layout, LayoutOutput
from iceshelf_capture.recognition import recognize_pdf
from iceshelf_capture.status import run_status
from iceshelf_capture.textlayer_execution import apply_textlayer_plan
from iceshelf_capture.textlayer_planning import create_textlayer_plan
from iceshelf_capture.worker_protocol import WorkerRequest
from iceshelf_capture.worker_runner import run_worker, staged_batch_job

pytestmark = pytest.mark.tessdata


@pytest.fixture(params=["Dest", "GoTo"])
def linked_run(request, tmp_path_factory):
    scan_run = request.getfixturevalue("layer_run")
    root = tmp_path_factory.mktemp("linked-layer")
    source = root / "source.pdf"
    with pikepdf.open(scan_run[1]) as scan, pikepdf.Pdf.new() as pdf:
        for _ in range(3):
            pdf.pages.append(scan.pages[0])
        link = pikepdf.Dictionary(
            Type=pikepdf.Name.Annot, Subtype=pikepdf.Name.Link, Rect=[20, 20, 40, 40]
        )
        destination = pikepdf.Array([pdf.pages[1].obj, pikepdf.Name.Fit])
        if request.param == "Dest":
            link.Dest = destination
        else:
            link.A = pikepdf.Dictionary(S=pikepdf.Name.GoTo, D=destination)
        pdf.pages[0].obj.Annots = [pdf.make_indirect(link)]
        pdf.save(source)
    original = source.read_bytes()
    profile = layer_profile()
    observation = root / "observations.json"
    observation.write_text(recognize_pdf(source, profile).model_dump_json())
    run = root / "run"
    apply_batch_plan(
        create_batch_plan(
            [source],
            Layout(
                schema_version="layout/1",
                outputs=(LayoutOutput(pages=("1:1", "1:2", "1:3")),),
            ),
        ),
        [source],
        run,
    )
    plan = create_textlayer_plan(run, [observation], profiles=(profile,))
    assert all(page.decision == "add" and page.lines for page in plan.outputs[0].pages)
    target = root / "layer"
    apply_textlayer_plan(plan, run, [observation], target)
    assert source.read_bytes() == original
    return run, plan, target


def test_internal_link_with_layered_target(linked_run):
    run, plan, target = linked_run
    derivative = target / "searchable-1.pdf"
    with pikepdf.open(derivative) as pdf:
        link = pdf.pages[0].obj.Annots[0]
        destination = link.Dest if "/Dest" in link else link.A.D
        assert destination[0].objgen == pdf.pages[1].obj.objgen
        assert destination[1] == pikepdf.Name.Fit
    for item, page in zip(
        independent(run / "result-1.pdf", derivative), plan.outputs[0].pages, strict=True
    ):
        assert item["identical"]
        assert all(
            " ".join(line.text.split()) in " ".join(item["text"].split()) for line in page.lines
        )
    assert run_status(target).state == "complete"


@pytest.mark.parametrize(
    "change", ["remove_link", "retarget", "drop_annots", "off_tree_page", "page_reference"]
)
def test_link_loss_rejected(linked_run, change):
    run, plan, target = linked_run
    with pikepdf.open(target / "searchable-1.pdf") as pdf:
        page = pdf.pages[0]
        link = page.obj.Annots[0]
        destination = link.Dest if "/Dest" in link else link.A.D
        if change == "remove_link":
            page.obj.Annots = []
        elif change == "drop_annots":
            del page.obj.Annots
        elif change == "off_tree_page":
            # A page-like dictionary outside the page tree has no index and fails closed.
            destination[0] = pdf.make_indirect(
                pikepdf.Dictionary(Type=pikepdf.Name.Page, MediaBox=[0, 0, 10, 10])
            )
        elif change == "page_reference":
            link.P = pdf.pages[2].obj
        else:
            # The wrong page has identical content and geometry to the real target.
            destination[0] = pdf.pages[2].obj
        data = io.BytesIO()
        pdf.save(data)
    with staged_batch_job(((run / "result-1.pdf").read_bytes(), data.getvalue()), 0) as (
        paths,
        _,
    ):
        with pytest.raises(IsolationError, match="OUTPUT_INVALID"):
            run_worker(
                WorkerRequest(
                    operation="textlayer_verify",
                    input_path=str(paths[0]),
                    input_paths=tuple(map(str, paths)),
                    layer_output=plan.outputs[0],
                    font_sha256=plan.font_sha256,
                ),
                mode=limits.DEFAULT_MODE,
                limits=limits.DEFAULT_LIMITS,
            )
