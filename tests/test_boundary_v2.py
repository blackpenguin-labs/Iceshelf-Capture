"""Comparison binding, model invariants, and proposal/3 compatibility."""

import json

import pytest
from pydantic import ValidationError

from iceshelf_capture.errors import CaptureError
from iceshelf_capture.models import SourcePage
from iceshelf_capture.models_boundary import (
    BoundarySetV2,
    BoundaryV2,
    Cue,
    load_boundary_set,
)
from iceshelf_capture.models_proposal import ProposalV2, ProposalV3, load_proposal
from iceshelf_capture.proposal_boundaries import validate_set
from iceshelf_capture.proposals import propose
from tests.test_boundary_models import PRODUCER, boundary_set, policy
from tests.test_proposals import observations, pdf
from tests.test_proposals import profile as profile

SHA = "a" * 64
IDS = [f"sha256:{SHA}:page:{n}" for n in range(1, 4)]
PAGES = [
    SourcePage(
        page_id=pid, page_number=n, media_box=(10, 20, 10 + width, 120), rotation_clockwise=0
    )
    for n, (pid, width) in enumerate(zip(IDS, (20, 40, 80), strict=True), 1)
]


def record(**changes):
    data = dict(
        source_page_id=IDS[2],
        decision="continues",
        confidence=0.9,
        cues=(Cue(kind="date", page="previous", location=((10, 10),)),),
        comparison_page_id=IDS[0],
        undecided_reason=None,
    )
    return BoundaryV2(**(data | changes))


def evidence(row):
    return BoundarySetV2(source_sha256=SHA, producer=PRODUCER, boundaries=(row,))


@pytest.mark.parametrize(
    "changes",
    [
        {"comparison_page_id": None},
        {"comparison_page_id": IDS[2]},
        {"undecided_reason": "model_unsure"},
        {
            "decision": "undecided",
            "confidence": 0.5,
            "cues": (),
            "undecided_reason": "model_unsure",
        },
        {"decision": "undecided", "confidence": None, "undecided_reason": "model_unsure"},
        {
            "decision": "undecided",
            "confidence": None,
            "cues": (),
            "undecided_reason": "blank_skipped",
        },
        {
            "decision": "undecided",
            "confidence": None,
            "cues": (),
            "comparison_page_id": None,
            "undecided_reason": "request_failed",
        },
    ],
)
def test_model_rejects_invalid_combinations(changes):
    with pytest.raises(ValidationError):
        record(**changes)


def test_required_keys_and_loader():
    data = record().model_dump(mode="json")
    for key in ("comparison_page_id", "undecided_reason"):
        with pytest.raises(ValidationError):
            BoundaryV2.model_validate({k: v for k, v in data.items() if k != key})
    assert load_boundary_set(evidence(record()).model_dump_json()) == evidence(record())
    with pytest.raises(CaptureError) as error:
        load_boundary_set('{"schema_version":"PRIVATE_CONTENT"}')
    assert "PRIVATE_CONTENT" not in str(error.value)


@pytest.mark.parametrize(
    "comparison",
    [
        f"sha256:{'b' * 64}:page:1",
        f"sha256:{SHA}:page:9",
        IDS[2],
    ],
)
def test_bad_comparisons(comparison):
    # model_copy also tests the inventory validator's defense against unchecked objects.
    row = record().model_copy(update={"comparison_page_id": comparison})
    invalid_set = evidence(record()).model_copy(update={"boundaries": (row,)})
    with pytest.raises(CaptureError, match="Invalid boundary comparison"):
        validate_set(invalid_set, policy(), SHA, PAGES)


def test_later_comparison_and_wrong_page_geometry():
    earlier = record(source_page_id=IDS[1], comparison_page_id=IDS[2])
    with pytest.raises(CaptureError):
        validate_set(evidence(earlier), policy(), SHA, PAGES)
    for page, point in (("this", (81, 1)), ("previous", (30, 1)), ("this", (-1, 0))):
        cue = Cue(kind="date", page=page, location=(point,))
        with pytest.raises(CaptureError) as error:
            validate_set(evidence(record(cues=(cue,))), policy(), SHA, PAGES)
        assert IDS[2] not in str(error.value)
    assert validate_set(evidence(record()), policy(), SHA, PAGES)[IDS[2]] == record()


def test_proposal_v3_roundtrip_and_v2_rejection(tmp_path, profile):
    path = pdf(tmp_path, 2)
    old = boundary_set(path, ["undecided", "undecided"])
    ids = [b.source_page_id for b in old.boundaries]
    rows = (
        BoundaryV2(
            **old.boundaries[0].model_dump(),
            comparison_page_id=None,
            undecided_reason="no_comparison",
        ),
        BoundaryV2(
            **old.boundaries[1].model_dump(),
            comparison_page_id=ids[0],
            undecided_reason="insert_conflict",
        ),
    )
    new = BoundarySetV2(source_sha256=old.source_sha256, producer=old.producer, boundaries=rows)
    obs = observations(path, profile, [(), ()])
    result = propose([path], [obs], profile, boundary_policy=policy(), boundary_sets=[new])
    assert type(result) is ProposalV3
    assert result.review[0].boundary.record.undecided_reason == "insert_conflict"
    assert load_proposal(result.model_dump_json()) == result
    payload = result.model_dump(mode="json") | {"schema_version": "proposal/2"}
    with pytest.raises(ValidationError):
        ProposalV2.model_validate(payload)
    with pytest.raises(CaptureError):
        load_proposal(json.dumps(payload))
