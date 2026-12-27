"""A page whose OCR output hit its bound says so in the text-layer plan and manifest (#72).

The page keeps a complete text source with the review reason OVERFLOW and is still planned
as `add`/`ocr`: a partly searchable page is worth more than none. `ocr_truncated` records it.
"""

import io
import json

import pikepdf
import pytest
from pydantic import ValidationError

from corpus.scansim import Distortion, simulate
from corpus.testpack import build
from iceshelf_capture.batch_compose import create_batch_plan
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.models_batch import Layout, LayoutOutput
from iceshelf_capture.models_recognition import OCRRules, RecognitionProfile
from iceshelf_capture.models_textlayer import TextLayerPlan
from iceshelf_capture.ocr_limits import OVERFLOW
from iceshelf_capture.publication import canonical_json
from iceshelf_capture.recognition import recognize_pdf
from iceshelf_capture.status import run_status
from iceshelf_capture.textlayer_execution import apply_textlayer_plan
from iceshelf_capture.textlayer_planning import create_textlayer_plan

pytestmark = pytest.mark.tessdata

PROFILE = RecognitionProfile(name="overflow", revision=1, dpi=200, ocr=OCRRules(languages=("deu",)))


@pytest.fixture(scope="module")
def scanned(tmp_path_factory):
    root = tmp_path_factory.mktemp("overflow")
    pack, _ = build()
    with pikepdf.open(io.BytesIO(pack)) as pdf:
        for index in reversed(range(len(pdf.pages))):
            if index != 4:
                del pdf.pages[index]
        data = io.BytesIO()
        pdf.save(data)
    source = root / "scan.pdf"
    source.write_bytes(simulate(data.getvalue(), [Distortion()]))
    observed = json.loads(recognize_pdf(source, PROFILE).model_dump_json())
    layout = Layout(schema_version="layout/1", outputs=(LayoutOutput(pages=("1:1",)),))
    run = root / "run"
    apply_batch_plan(create_batch_plan([source], layout), [source], run)
    return root, run, observed


def _plan(scanned, name, review):
    root, run, observed = scanned
    observed = json.loads(json.dumps(observed))
    for item in observed["observations"]:
        if item["kind"] == "text_source" and review:
            item["review"] = [OVERFLOW]
    path = root / f"{name}.json"
    path.write_text(json.dumps(observed))
    return create_textlayer_plan(run, [path], profiles=(PROFILE,)), run, path


def test_a_page_within_the_bound_keeps_its_plan_bytes(scanned):
    plan, _, _ = _plan(scanned, "plain", review=False)
    page = plan.outputs[0].pages[0]
    assert (page.decision, page.reason, page.ocr_truncated) == ("add", "ocr", None)
    assert b"ocr_truncated" not in canonical_json(plan.model_dump(mode="json"))


def test_a_truncated_page_is_named_in_plan_and_manifest(scanned, tmp_path):
    plan, run, observations = _plan(scanned, "overflow", review=True)
    page = plan.outputs[0].pages[0]
    assert (page.decision, page.reason, page.ocr_truncated) == ("add", "ocr", True)
    target = tmp_path / "searchable"
    apply_textlayer_plan(plan, run, [observations], target)
    for name in ("plan.json", "manifest.json"):
        output = json.loads((target / name).read_text())["outputs"][0]
        assert output.get("output", output)["pages"][0]["ocr_truncated"] is True
    assert run_status(target).state == "complete"
    stored = (target / "plan.json").read_text()
    assert TextLayerPlan.model_validate_json(stored) == plan


def test_the_field_is_true_or_absent(scanned):
    plan, _, _ = _plan(scanned, "shape", review=True)
    data = plan.model_dump(mode="json")
    data["outputs"][0]["pages"][0]["ocr_truncated"] = False
    with pytest.raises(ValidationError):
        TextLayerPlan.model_validate_json(json.dumps(data))
