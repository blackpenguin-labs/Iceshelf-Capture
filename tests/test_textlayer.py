"""Searchable derivatives: real strict workers, independent reader and negative controls."""

import io
import json
import subprocess
import sys

import pikepdf
import pytest

from corpus.scansim import Distortion, simulate
from corpus.testpack import build
from iceshelf_capture import limits
from iceshelf_capture.batch_compose import create_batch_plan
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.errors import CaptureError, IsolationError
from iceshelf_capture.models_batch import Layout, LayoutOutput
from iceshelf_capture.models_observation import ObservationSet
from iceshelf_capture.models_recognition import OCRRules, RecognitionProfile
from iceshelf_capture.publication import sha256
from iceshelf_capture.recognition import recognize_pdf
from iceshelf_capture.status import run_status
from iceshelf_capture.textlayer_execution import apply_textlayer_plan
from iceshelf_capture.textlayer_planning import create_textlayer_plan
from iceshelf_capture.worker_protocol import WorkerRequest
from iceshelf_capture.worker_runner import run_worker, staged_batch_job

pytestmark = pytest.mark.tessdata


def layer_profile():
    return RecognitionProfile(
        name="layer-test", revision=1, dpi=200, ocr=OCRRules(languages=("deu",))
    )


@pytest.fixture(scope="module")
def layer_run(tmp_path_factory):
    root = tmp_path_factory.mktemp("textlayer")
    pack, _ = build()
    with pikepdf.open(io.BytesIO(pack)) as pdf:
        for index in reversed(range(len(pdf.pages))):
            if index != 4:
                del pdf.pages[index]
        data = io.BytesIO()
        pdf.save(data)
    source = root / "scan.pdf"
    source.write_bytes(simulate(data.getvalue(), [Distortion()]))
    profile = layer_profile()
    observed = recognize_pdf(source, profile)
    observation = root / "observations.json"
    observation.write_text(observed.model_dump_json())
    plan = create_batch_plan(
        [source],
        Layout(
            schema_version="layout/1",
            outputs=(LayoutOutput(pages=("1:1", "1:1@90+copy", "1:1@180+copy", "1:1@270+copy")),),
        ),
    )
    run = root / "run"
    apply_batch_plan(plan, [source], run)
    layer = create_textlayer_plan(run, [observation], profiles=(profile,))
    target = root / "searchable"
    manifest = apply_textlayer_plan(layer, run, [observation], target)
    return root, source, run, observation, layer, target, manifest


def independent(source, derivative):
    # Deliberately a separate process, independent of the native writer/verifier.
    code = """
import json, sys
import pypdfium2 as p
with p.PdfDocument(sys.argv[1]) as a, p.PdfDocument(sys.argv[2]) as b:
    result=[]
    for i in range(len(a)):
        x,y=a[i],b[i]
        t=y.get_textpage()
        xb=x.render(scale=150/72).to_pil()
        yb=y.render(scale=150/72).to_pil()
        result.append({'identical': xb.size==yb.size and xb.tobytes()==yb.tobytes(),
                       'text': t.get_text_bounded()})
        t.close();x.close();y.close()
    print(json.dumps(result))
"""
    return json.loads(
        subprocess.check_output(
            [sys.executable, "-I", "-c", code, str(source), str(derivative)], text=True
        )
    )


def test_searchable_copy_rotation_pixels_and_originals(layer_run):
    root, source, run, observation, plan, target, manifest = layer_run
    assert all(p.decision == "add" for p in plan.outputs[0].pages)
    assert [p.is_copy for p in plan.outputs[0].pages] == [False, True, True, True]
    result = independent(run / "result-1.pdf", target / "searchable-1.pdf")
    for item, page in zip(result, plan.outputs[0].pages, strict=True):
        assert item["identical"]
        text = " ".join(item["text"].split())
        assert page.lines and all(" ".join(line.text.split()) in text for line in page.lines)
    assert sha256(source.read_bytes()) == plan.observations[0].source_sha256
    assert sha256((run / "result-1.pdf").read_bytes()) == plan.outputs[0].source_sha256
    assert sha256(observation.read_bytes()) == plan.observations[0].sha256
    assert sha256((run / "manifest.json").read_bytes()) == plan.run.manifest_sha256
    assert sha256((run / "COMPLETE").read_bytes()) == plan.run.receipt_sha256
    assert manifest.font_sha256 == plan.font_sha256
    assert run_status(target).state == "complete"


@pytest.mark.parametrize(
    "change", ["append", "operator", "earlier", "rotate", "remove_font", "catalog", "page_aa"]
)
def test_fresh_verification_rejects_tampering(layer_run, change):
    _, _, run, _, plan, target, _ = layer_run
    source = (run / "result-1.pdf").read_bytes()
    derivative = (target / "searchable-1.pdf").read_bytes()
    with pikepdf.open(io.BytesIO(derivative)) as pdf:
        page = pdf.pages[0]
        streams = page.obj.Contents
        if change == "append":
            streams[-1].write(streams[-1].read_bytes().replace(b"3 Tr", b"0 Tr"))
        elif change == "operator":
            streams[-1].write(streams[-1].read_bytes() + b"0 0 m\n")
        elif change == "earlier":
            streams[0].write(streams[0].read_bytes() + b"0 0 m\n")
        elif change == "rotate":
            page.rotate(90, relative=True)
        elif change == "catalog":
            pdf.Root.OpenAction = pikepdf.Dictionary(S=pikepdf.Name.JavaScript, JS="test")
        elif change == "page_aa":
            page.obj.AA = pikepdf.Dictionary(
                O=pikepdf.Dictionary(S=pikepdf.Name.JavaScript, JS="test")
            )
        else:
            del page.Resources.Font["/SPCAPText"]
        output = io.BytesIO()
        pdf.save(output)
    with staged_batch_job((source, output.getvalue()), 0) as (paths, _):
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


@pytest.mark.parametrize("change", ["stale", "forged", "ambiguous"])
def test_observation_binding_rejected(layer_run, tmp_path, change):
    _, _, run, observation, plan, _, _ = layer_run
    value = json.loads(observation.read_text())
    if change == "stale":
        value["observations"][-1]["value"] = "changed OCR text"
    elif change == "forged":
        value["observations"][-1]["source_sha256"] = "0" * 64
    changed = tmp_path / "changed.json"
    changed.write_text(json.dumps(value))
    paths = [changed, observation] if change == "ambiguous" else [changed]
    target = tmp_path / "bad"
    with pytest.raises(CaptureError):
        apply_textlayer_plan(plan, run, paths, target)
    assert not target.exists()


def test_resume_keeps_published_pdf(layer_run, tmp_path, monkeypatch):
    _, _, run, observation, plan, _, _ = layer_run
    from iceshelf_capture.resume import Run

    target = tmp_path / "interrupted"
    original = Run.json

    def fail(self, name, value):
        if name == "plan.json":
            raise CaptureError("test interruption")
        original(self, name, value)

    with monkeypatch.context() as patch:
        patch.setattr(Run, "json", fail)
        with pytest.raises(CaptureError, match="test interruption"):
            apply_textlayer_plan(plan, run, [observation], target)
    before = (target / "searchable-1.pdf").read_bytes()
    inode = (target / "searchable-1.pdf").stat().st_ino
    assert not (target / "COMPLETE").exists()
    assert run_status(target).state == "resumable"
    apply_textlayer_plan(plan, run, [observation], target, resume=True)
    assert (target / "searchable-1.pdf").read_bytes() == before
    assert (target / "searchable-1.pdf").stat().st_ino == inode
    assert run_status(target).state == "complete"
    with pytest.raises(CaptureError, match="already complete"):
        apply_textlayer_plan(plan, run, [observation], target, resume=True)


@pytest.mark.parametrize(
    "kind", ["hybrid", "native", "incomplete", "not_required", "no_observation"]
)
def test_skip_reasons(layer_run, tmp_path, kind):
    _, _, run, observation, _, _, _ = layer_run
    raw = json.loads(observation.read_text())
    source = next(o for o in raw["observations"] if o["kind"] == "text_source")
    raw["observations"] = [] if kind == "no_observation" else [source]
    if kind in ("hybrid", "native"):
        source["text_source"].update(
            page_class=kind,
            character_count=10,
            image_coverage=1.0 if kind == "hybrid" else 0.0,
            decision="text_layer",
            status="not_required",
        )
    elif kind == "incomplete":
        source["raster"] = None  # as the parent records a page that the worker limits stopped
        source["text_source"].update(
            page_class=None, character_count=None, image_coverage=None, status="incomplete"
        )
    elif kind == "not_required":
        source["text_source"].update(decision="text_layer", status="not_required")
    observed = tmp_path / "skip.json"
    observed.write_text(ObservationSet.model_validate_json(json.dumps(raw)).model_dump_json())
    plan = create_textlayer_plan(run, [observed], profiles=(layer_profile(),))
    assert all(p.decision == "skip" and p.reason == kind for p in plan.outputs[0].pages)
    target = tmp_path / "skipped"
    result = apply_textlayer_plan(plan, run, [observed], target)
    assert result.outputs[0].sha256 is None
    assert not list(target.glob("*.pdf"))
    assert run_status(target).state == "complete"
