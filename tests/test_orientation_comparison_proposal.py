"""A stored orientation comparison becomes a rotation only with the evidence of its page (#85)."""

import pytest

from iceshelf_capture.errors import CaptureError
from iceshelf_capture.models_observation import Engine
from iceshelf_capture.models_recognition import GeometryRules, OCRRules
from iceshelf_capture.proposals import propose
from tests.test_orientation_comparison import (
    RASTER,
    REVIEW,
    RULES,
    UNDECIDED,
    UPRIGHT,
    UPSIDE_DOWN,
    evidence,
    line,
    page_items,
)
from tests.test_proposals import observations, pdf
from tests.test_proposals import profile as _separator_profile

separator_profile = _separator_profile


def proposal(tmp_path, base, items, pages=1, named=(1,)):
    policy = base.model_copy(
        update={
            "geometry": GeometryRules(skew=False, ocr_comparison=RULES),
            "ocr": OCRRules(languages=("deu",)),
            "dpi": RASTER.dpi,
        }
    )
    path = pdf(tmp_path, pages)
    obs = observations(path, policy, [()])
    binding = {
        "source_page_id": f"sha256:{obs.source_sha256}:page:1",
        "source_sha256": obs.source_sha256,
        "profile": obs.profile,
    }
    found = tuple(each.model_copy(update=binding) for each in items)
    obs = obs.model_copy(update={"pages": named, "observations": (*obs.observations, *found)})
    return propose([path], [obs], policy)


def rotations(result):
    return [action for action in result.actions if action.operation == "rotate"]


@pytest.mark.parametrize("osd", [(180, 3.0), (0, 2.0), (90, 1.0)])
def test_a_decided_turn_becomes_a_rotation_with_its_evidence(tmp_path, separator_profile, osd):
    result = proposal(tmp_path, separator_profile, page_items(osd=osd))
    assert result.layout.outputs[0].pages == ("1:1@180",)
    (action,) = rotations(result)
    assert action.evidence[0].orientation_comparison == UPSIDE_DOWN
    assert "OCR comparison" in action.reason
    assert not result.review and not result.notices


def test_a_decided_upright_page_needs_no_review(tmp_path, separator_profile):
    result = proposal(tmp_path, separator_profile, page_items(UPRIGHT, applied=0))
    assert result.layout.outputs[0].pages == ("1:1",)
    assert not rotations(result) and not result.review and not result.notices


def test_an_undecided_page_still_blocks(tmp_path, separator_profile):
    result = proposal(tmp_path, separator_profile, page_items(UNDECIDED, applied=0, review=REVIEW))
    assert result.layout is None and not rotations(result)
    assert result.review[0].reason == "uncertain_orientation"


@pytest.mark.parametrize(
    "items",
    [
        page_items(evidence(*UPRIGHT.readings, decided=180)),  # against its readings
        page_items(osd=(180, 20.0)),  # a comparison although OSD was certain
        page_items(review=REVIEW),  # decided, but still under review
        page_items()[:1],  # no text source and no lines at all
        [*page_items(), page_items()[1]],  # two text sources
        page_items(None, applied=0, review=REVIEW),  # the due comparison is gone
        page_items()[1:],  # the orientation is gone, but its turn was applied
        page_items(UNDECIDED, applied=0, review=REVIEW)[1:],
        [],  # a covered page without any observation
        page_items(
            lines=[line(180).model_copy(update={"engine": Engine(name="x", version="1")})] * 5
        ),
        # The profile reads scanned pages only.
        [
            each.model_copy(
                update={
                    "text_source": each.text_source.model_copy(
                        update={"page_class": "native", "character_count": 9, "image_coverage": 0.0}
                    )
                }
            )
            if each.text_source
            else each
            for each in page_items()
        ],
        page_items(lines=[line(180, confidence=0.1)] * 5),
    ],
)
def test_a_proposal_does_not_trust_a_comparison_its_page_contradicts(
    tmp_path, separator_profile, items
):
    with pytest.raises(CaptureError, match="[Oo]rientation evidence"):
        proposal(tmp_path, separator_profile, items)


def test_a_page_that_the_set_does_not_cover_is_reported_and_not_refused(
    tmp_path, separator_profile
):
    result = proposal(tmp_path, separator_profile, page_items(), pages=2)
    assert result.layout is None and len(rotations(result)) == 1
    assert {(each.reason, each.source_page_id) for each in result.review} >= {
        ("missing_observations", None),
        ("uncertain_orientation", "input-1:page:2"),
    }


@pytest.mark.parametrize("items", [page_items(), page_items(UNDECIDED, applied=0, review=REVIEW)])
def test_observations_of_a_page_that_the_set_does_not_name_are_refused(
    tmp_path, separator_profile, items
):
    with pytest.raises(CaptureError, match="[Oo]rientation evidence"):
        proposal(tmp_path, separator_profile, items, pages=2, named=(2,))
