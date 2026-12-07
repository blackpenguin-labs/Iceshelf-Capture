"""Strict text-free evidence contracts and explicitly versioned proposals."""

import json

import pytest
from pydantic import ValidationError

from iceshelf_capture.errors import CaptureError
from iceshelf_capture.models_boundary import Boundary, BoundaryPolicy, BoundarySet, Cue, Producer
from iceshelf_capture.models_proposal import ProposalReviewV2, load_proposal

PRODUCER = Producer(engine="synthetic", engine_version="1", provider="local", prompt_revision="1")
CUE = Cue(kind="letterhead", page="this")


def policy(**changes):
    return BoundaryPolicy(
        **(
            {
                "min_confidence": 0.8,
                "approved": (PRODUCER,),
                "release": "automatic",
                "separators": "review_conflicts",
            }
            | changes
        )
    )


def boundary_set(path, decisions, *, confidence=0.93, producer=PRODUCER):
    from iceshelf_capture.publication import sha256

    digest = sha256(path.read_bytes())
    return BoundarySet(
        source_sha256=digest,
        producer=producer,
        boundaries=tuple(
            Boundary(
                source_page_id=f"sha256:{digest}:page:{n}",
                decision=decision,
                confidence=None if decision == "undecided" else confidence,
                cues=() if decision == "undecided" else (CUE,),
            )
            for n, decision in enumerate(decisions, 1)
            if decision is not None
        ),
    )


@pytest.mark.parametrize("decision", ["starts_document", "continues", "undecided"])
def test_boundary_coupling(decision):
    confidence = None if decision == "undecided" else 0.93
    record = Boundary(
        source_page_id="page",
        decision=decision,
        confidence=confidence,
        cues=() if decision == "undecided" else (CUE,),
    )
    assert Boundary.model_validate_json(record.model_dump_json()) == record
    for bad in (
        {"confidence": 0.1} if decision == "undecided" else {"confidence": None, "cues": ()},
    ):
        for field, value in bad.items():
            with pytest.raises(ValidationError):
                Boundary.model_validate_json(
                    json.dumps(record.model_dump(mode="json") | {field: value})
                )


@pytest.mark.parametrize("confidence", [-0.1, 1.01, float("inf"), float("nan")])
def test_confidence_bounds(confidence):
    with pytest.raises(ValidationError):
        Boundary(source_page_id="page", decision="continues", confidence=confidence, cues=(CUE,))
    with pytest.raises(ValidationError):
        BoundaryPolicy(
            min_confidence=confidence,
            approved=(PRODUCER,),
            release="review",
            separators="authoritative",
        )


def test_policy_required_bounds_and_approval():
    good = policy().model_dump(mode="json")
    for field in ("min_confidence", "approved", "release", "separators"):
        invalid = good.copy()
        invalid.pop(field)
        with pytest.raises(ValidationError):
            BoundaryPolicy.model_validate_json(json.dumps(invalid))
    for changes in (
        {"min_confidence": 0},
        {"approved": []},
        {"approved": [good["approved"][0]] * 9},
    ):
        with pytest.raises(ValidationError):
            BoundaryPolicy.model_validate_json(json.dumps(good | changes))
    assert policy().approved == (PRODUCER,)
    assert policy().approved[0] != PRODUCER.model_copy(update={"prompt_revision": "2"})


@pytest.mark.parametrize("identifier", ["private text", "", "a" * 129, "秘密", "a\n"])
def test_bounded_producer(identifier):
    for field in Producer.model_fields:
        with pytest.raises(ValidationError):
            Producer.model_validate_json(json.dumps(PRODUCER.model_dump() | {field: identifier}))


def test_no_free_text_and_cue_bounds():
    for model, value in ((Cue, CUE), (Producer, PRODUCER)):
        with pytest.raises(ValidationError):
            model.model_validate_json(
                json.dumps(value.model_dump(mode="json") | {"text": "secret"})
            )
    with pytest.raises(ValidationError):
        Boundary(source_page_id="page", decision="continues", confidence=1.0, cues=(CUE,) * 17)
    cue = Cue(kind="closing", page="previous", location=((1.0, 2.0), (3.0, 2.0), (2.0, 4.0)))
    assert Cue.model_validate_json(cue.model_dump_json()) == cue


def test_finding_coupling_and_dispatch_errors():
    for reason in (
        "uncertain_boundary",
        "boundary_conflicts_with_separator",
        "ai_split_requires_review",
    ):
        with pytest.raises(ValidationError):
            ProposalReviewV2(reason=reason, source_page_id="input-1:page:1")
    with pytest.raises(ValidationError):
        ProposalReviewV2(reason="missing_boundary_observations")
    with pytest.raises(CaptureError, match="Invalid proposal"):
        load_proposal('{"schema_version":"secret"}')


@pytest.mark.parametrize("model", [BoundaryPolicy, BoundarySet])
def test_schema_versions_and_free_text_are_rejected(model):
    if model is BoundaryPolicy:
        valid = policy().model_dump(mode="json")
    else:
        valid = BoundarySet(source_sha256="0" * 64, producer=PRODUCER, boundaries=()).model_dump(
            mode="json"
        )
    for change in ({"schema_version": "PRIVATE_CONTENT"}, {"text": "PRIVATE_CONTENT"}):
        with pytest.raises(ValidationError):
            model.model_validate_json(json.dumps(valid | change))
