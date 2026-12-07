"""Pure, native-free optional-content mapping and legacy schema compatibility."""

import pytest

from iceshelf_capture.errors import CaptureError
from iceshelf_capture.feature_status import report_adapter
from iceshelf_capture.models import SourceDocument
from iceshelf_capture.models_features import DocumentFeatures
from iceshelf_capture.models_optional_content import (
    OptionalConfig,
    OptionalContent,
    OptionalGroup,
    OptionalPage,
)
from iceshelf_capture.optional_content_planning import encoded, plan_optional_content


def evidence(intent='[{"name":"/View"}]'):
    return OptionalContent(
        groups=tuple(
            OptionalGroup(
                name_digest=str(k) * 64, intent=intent, usage_digest="a" * 64, visible=bool(k)
            )
            for k in range(2)
        ),
        pages=(OptionalPage(groups=(0,)), OptionalPage(groups=(1,))),
        config=OptionalConfig(
            intent=intent,
            order=encoded([{"text": "Layers"}, {"group": 0}, [{"group": 1}]]),
            radio=encoded([[{"group": 0}, {"group": 1}]]),
            locked=encoded([{"group": 0}]),
        ),
    )


def test_projection_reorders_copies_and_filters_nested_structures():
    source = evidence()
    plan = plan_optional_content([source], [(0, 2), (0, 2)])
    assert plan.origins == ((0, 1),)
    assert plan.evidence.groups == (source.groups[1],)
    assert plan.evidence.pages == (OptionalPage(groups=(0,)),) * 2
    assert plan.evidence.config.order == encoded([{"text": "Layers"}, [{"group": 0}]])
    assert plan.evidence.config.radio == encoded([[{"group": 0}]])
    assert plan.evidence.config.locked == "[]"


def test_merge_first_appearance_and_conflicting_intent():
    first, second = evidence(), evidence()
    plan = plan_optional_content([first, second], [(1, 2), (0, 1)])
    assert plan.origins == ((1, 1), (0, 0))
    assert [g.visible for g in plan.evidence.groups] == [True, False]
    with pytest.raises(CaptureError, match="Intent"):
        plan_optional_content([first, evidence('[{"name":"/Design"}]')], [(0, 1), (1, 1)])
    with pytest.raises(CaptureError, match="malformed"):
        plan_optional_content([None], [(0, 1)])


@pytest.mark.parametrize("version", [1, 2, 3, 4])
def test_legacy_features_and_reports_remain_readable(version):
    features = DocumentFeatures(
        schema_version="features/1",
        source=SourceDocument(sha256="b" * 64, size_bytes=100, page_count=1),
    ).model_dump(mode="json")
    features.pop("optional_content_configs")
    features.pop("optional_content_problem")
    assert DocumentFeatures.model_validate_json(encoded(features)).schema_version == "features/1"
    report = {
        "schema_version": f"feature-report/{version}",
        "plan_digest": "c" * 64,
        "inputs": [features],
        "removed": [],
    }
    assert (
        report_adapter.validate_json(encoded(report)).schema_version == f"feature-report/{version}"
    )
