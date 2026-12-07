"""textlayer-plan/2 and /3 stay byte-identical; deskew-aware runs plan as /4 (#12).

Adding a deskew field to the shared page model changed the canonical serialization and
therefore the digest of every existing textlayer-plan/2 and /3 artifact. The page model
is reverted to its pre-deskew shape and deskew-aware runs use the additive
textlayer-plan/4 and textlayer-manifest/4. The artifact below is literal pre-change
JSON: its digest was computed with the d00d5ab code (the branch base) and must keep
validating unchanged.
"""

import json

import pytest
from pydantic import ValidationError

from iceshelf_capture.models_textlayer import (
    TextLayerPlan,
    TextLayerPlanV2,
    TextLayerPlanV4,
)
from iceshelf_capture.textlayer_planning import digest_plan

DIGEST_3 = "ec61736eb7f134e161b6bd30f34bc76fdd21a2ec09cfc9af0bdfd13bddb4c55d"
DIGEST_2 = "4e1f229b06f55f6ea2351631160ee884ef4ccdc3b12b8dc7ead11e04ce7fb248"

# A literal textlayer-plan/3 artifact exactly as the d00d5ab code serialized it: no
# "deskew" key anywhere. The digest is the one d00d5ab's digest_plan computed for it.
PLAN_3 = json.dumps(
    {
        "font_sha256": "4" * 64,
        "observations": [
            {
                "profile": {"name": "ref-profile", "revision": 1},
                "profile_content": {
                    "codes": {
                        "separator_symbologies": [],
                        "separator_values": [],
                        "symbologies": ["QRCode"],
                    },
                    "dpi": 200.0,
                    "name": "ref-profile",
                    "ocr": None,
                    "revision": 1,
                    "schema_version": "recognition-profile/1",
                    "zones": None,
                },
                "profile_sha256": "3" * 64,
                "sha256": "2" * 64,
                "source_sha256": "ab" * 32,
            }
        ],
        "outputs": [
            {
                "derivative_file": "searchable-1.pdf",
                "pages": [
                    {
                        "decision": "add",
                        "is_copy": False,
                        "line_count": 1,
                        "lines": [
                            {
                                "polygon": [
                                    [10.0, 20.0],
                                    [60.0, 20.0],
                                    [60.0, 32.0],
                                    [10.0, 32.0],
                                ],
                                "text": "Review fixture",
                            }
                        ],
                        "media_box": [0.0, 0.0, 595.2756, 841.8898],
                        "min_confidence": 0.6,
                        "ocr_confidence": 0.9,
                        "page_number": 1,
                        "reason": "ocr",
                        "rotation_clockwise": 0,
                        "source_digest": "cd" * 32,
                        "source_page_id": f"sha256:{'ab' * 32}:page:1",
                        "stream_sha256": None,
                    }
                ],
                "source_file": "result-1.pdf",
                "source_sha256": "ab" * 32,
            }
        ],
        "plan_digest": DIGEST_3,
        "run": {
            "manifest_sha256": "0" * 64,
            "outputs": [{"file_name": "result-1.pdf", "sha256": "ab" * 32}],
            "receipt_sha256": "1" * 64,
        },
        "schema_version": "textlayer-plan/3",
    }
)


def test_literal_plan_3_artifact_keeps_its_digest():
    plan = TextLayerPlan.model_validate_json(PLAN_3)
    assert plan.plan_digest == DIGEST_3
    assert digest_plan(plan) == DIGEST_3
    assert plan.model_dump(mode="json") == json.loads(PLAN_3)
    assert "deskew" not in PLAN_3


def test_literal_plan_2_artifact_keeps_its_digest():
    raw = json.loads(PLAN_3)
    raw["schema_version"] = "textlayer-plan/2"
    raw["plan_digest"] = DIGEST_2
    plan = TextLayerPlanV2.model_validate_json(json.dumps(raw))
    assert plan.schema_version == "textlayer-plan/2"
    assert digest_plan(plan) == DIGEST_2


def test_deskew_pages_only_exist_in_plan_4():
    raw = json.loads(PLAN_3)
    with_deskew = {
        **raw,
        "schema_version": "textlayer-plan/4",
        "outputs": [
            {
                **raw["outputs"][0],
                "pages": [{**raw["outputs"][0]["pages"][0], "deskew": None}],
            }
        ],
    }
    plan = TextLayerPlanV4.model_validate_json(json.dumps(with_deskew))
    assert plan.outputs[0].pages[0].deskew is None
    # The /3 model rejects the deskew key, so the versions cannot be confused.
    with pytest.raises(ValidationError):
        TextLayerPlan.model_validate_json(json.dumps(with_deskew))
