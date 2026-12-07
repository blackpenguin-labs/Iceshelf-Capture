"""Focused family and batch provenance regressions for issue #160."""

import json

import pytest
from batch_helpers import make_input, make_plan
from test_status import _historical_run, _resign_manifest

from iceshelf_capture import provenance
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.batch_planning import digest_batch_plan
from iceshelf_capture.models_batch import (
    ManifestV3,
    ManifestV4,
    ManifestV5,
    PlanV3,
    PlanV4,
    PlanV5,
)
from iceshelf_capture.models_textlayer import TextLayerPlanV1
from iceshelf_capture.status import run_status
from iceshelf_capture.textlayer_planning import digest_plan


def _textlayer_plan():
    """A digest-consistent synthetic plan unrelated to the organization outputs."""
    plan = TextLayerPlanV1.model_validate_json(
        json.dumps(
            {
                "run": {"manifest_sha256": "a" * 64, "receipt_sha256": "b" * 64, "outputs": []},
                "observations": [],
                "font_sha256": "c" * 64,
                "outputs": [
                    {
                        "source_file": "result-1.pdf",
                        "source_sha256": "d" * 64,
                        "derivative_file": None,
                        "pages": [
                            {
                                "page_number": 1,
                                "source_page_id": "input-1:page:1",
                                "is_copy": False,
                                "media_box": [0, 0, 300, 400],
                                "rotation_clockwise": 0,
                                "source_digest": "e" * 64,
                                "decision": "skip",
                                "reason": "native",
                                "lines": [],
                                "stream_sha256": None,
                                "line_count": 0,
                            }
                        ],
                    }
                ],
                "plan_digest": "0" * 64,
            }
        )
    )
    return plan.model_copy(update={"plan_digest": digest_plan(plan)})


@pytest.mark.parametrize("schema", [1, 3])
def test_textlayer_plan_rejects_organization_receipt_and_manifest(tmp_path, schema):
    output = _historical_run(tmp_path, schema)
    plan = _textlayer_plan()
    (output / "plan.json").write_text(plan.model_dump_json())
    receipt_path = output / "COMPLETE"
    receipt = json.loads(receipt_path.read_bytes())
    receipt["plan_digest"] = plan.plan_digest
    receipt_path.write_text(json.dumps(receipt))
    manifest = json.loads((output / "manifest.json").read_bytes())
    manifest["plan_digest"] = plan.plan_digest
    _resign_manifest(output, manifest)
    assert run_status(output).reason == "complete_invalid"


def test_organization_plan_rejects_textlayer_receipt(tmp_path):
    output = _historical_run(tmp_path, 3)
    path = output / "COMPLETE"
    receipt = json.loads(path.read_bytes())
    receipt["schema_version"] = "textlayer-completion/1"
    path.write_text(json.dumps(receipt))
    assert run_status(output).reason == "complete_invalid"


@pytest.fixture(params=[PlanV3, PlanV4, PlanV5])
def batch_with_exclusion(tmp_path, request):
    sources = [make_input(tmp_path / f"input-{i}.pdf", str(i)) for i in (1, 2)]
    plan = make_plan(
        sources,
        [[(1, 1, 0, False), (2, 1, 0, False), (2, 2, 0, False)]],
        exclusions=[(1, 2, "synthetic separator")],
    )
    data = plan.model_dump(mode="json")
    data["schema_version"] = request.param.model_fields["schema_version"].default
    plan = request.param.model_validate_json(json.dumps(data))
    plan = plan.model_copy(update={"plan_digest": digest_batch_plan(plan)})
    output = tmp_path / "batch"
    apply_batch_plan(plan, sources, output)
    assert run_status(output).state == "complete"
    return output


def test_expected_provenance_does_not_enumerate_declared_pages(tmp_path, monkeypatch):
    source = make_input(tmp_path / "input.pdf", "bounded")
    plan = make_plan([source], [[(1, 1, 0, False)]], exclusions=[(1, 2, "synthetic separator")])
    data = plan.model_dump(mode="json")
    data["inputs"][0]["source"]["page_count"] = 10**9
    plan = PlanV3.model_validate_json(json.dumps(data))
    plan = plan.model_copy(update={"plan_digest": digest_batch_plan(plan)})

    def guard(*args):
        raise AssertionError("Provenance must not enumerate declared pages")

    monkeypatch.setattr(provenance, "range", guard, raising=False)
    expected = provenance.expected_provenance(plan)
    assert expected["outputs"][0]["pages"][0]["input_id"] == "input-1"
    assert expected["excluded"][0]["input_id"] == "input-1"


@pytest.mark.parametrize("target", ["pages", "excluded"])
def test_unknown_input_prefix_disagrees(batch_with_exclusion, target):
    output = batch_with_exclusion
    data = json.loads((output / "plan.json").read_bytes())
    plan_type = {"plan/3": PlanV3, "plan/4": PlanV4, "plan/5": PlanV5}[data["schema_version"]]
    entries = data["outputs"][0]["pages"] if target == "pages" else data["exclusions"]
    entries[0]["source_page_id"] = "input-999:page:1"
    plan = plan_type.model_validate_json(json.dumps(data))
    manifest = json.loads((output / "manifest.json").read_bytes())
    entries = manifest["outputs"][0]["pages"] if target == "pages" else manifest["excluded"]
    entries[0]["source_page_id"] = "input-999:page:1"
    expected = provenance.expected_provenance(plan)
    entries = expected["outputs"][0]["pages"] if target == "pages" else expected["excluded"]
    assert entries[0]["input_id"] is None
    with pytest.raises(provenance.CaptureError, match="provenance disagrees"):
        manifest_type = {
            "manifest/3": ManifestV3,
            "manifest/4": ManifestV4,
            "manifest/5": ManifestV5,
        }[manifest["schema_version"]]
        provenance.verify_provenance(plan, manifest_type.model_validate_json(json.dumps(manifest)))


@pytest.mark.parametrize("target", ["page_input", "exclusion_input", "reason", "inputs"])
def test_batch_rejects_plan_derived_provenance(batch_with_exclusion, target):
    output = batch_with_exclusion
    manifest = json.loads((output / "manifest.json").read_bytes())
    if target == "page_input":
        manifest["outputs"][0]["pages"][0]["input_id"] = "input-2"
    elif target == "exclusion_input":
        manifest["excluded"][0]["input_id"] = "input-2"
    elif target == "reason":
        manifest["excluded"][0]["reason"] = "different valid reason"
    else:
        manifest["inputs"][0]["source"]["sha256"] = "0" * 64
    _resign_manifest(output, manifest)
    assert run_status(output).reason == "complete_invalid"
