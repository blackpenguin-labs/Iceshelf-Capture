"""Every decision-table cell, binding failure, and unchanged geometry interaction."""

import json

import pytest
from pydantic import ValidationError

from corpus.testpack import SEPARATOR_VALUE
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.models_boundary import BoundaryEvidence
from iceshelf_capture.models_proposal import Proposal, ProposalV2, load_proposal
from iceshelf_capture.proposal_boundaries import digest
from iceshelf_capture.proposals import propose
from tests.test_boundary_models import PRODUCER, boundary_set, policy
from tests.test_proposals import observations, pdf
from tests.test_proposals import profile as separator_profile

profile = separator_profile


def run(path, profile, decisions, *, codes=None, confidence=0.93, **options):
    codes = codes or [()] * len(decisions)
    boundaries = boundary_set(path, decisions, confidence=confidence)
    return propose(
        [path],
        [observations(path, profile, codes)],
        profile,
        boundary_sets=[boundaries],
        boundary_policy=policy(**options),
    )


@pytest.mark.parametrize("position", ["input", "plain", "segment", "separator_interior"])
@pytest.mark.parametrize("decision", ["starts_document", "continues", "undecided", "low", None])
@pytest.mark.parametrize("separators", ["authoritative", "review_conflicts"])
def test_decision_table(tmp_path, profile, position, decision, separators):
    # Each row has a located target. Separator records themselves never decide.
    codes = (
        [(SEPARATOR_VALUE,), (), ()]
        if position in ("segment", "separator_interior")
        else [(), (), ()]
    )
    target = {"input": 1, "plain": 2, "segment": 2, "separator_interior": 3}[position]
    decisions = ["continues"] * 3
    decisions[target - 1] = "starts_document" if decision == "low" else decision
    path = pdf(tmp_path, 3)
    result = run(
        path,
        profile,
        decisions,
        codes=codes,
        confidence=0.1 if decision == "low" else 0.93,
        separators=separators,
    )
    pid = f"input-1:page:{target}"
    expected_review = None
    expected_notice = None
    ai = position == "plain" and decision == "starts_document"
    if decision is None:
        expected_review = "missing_boundary_observations"
    elif position == "plain" and decision in ("undecided", "low"):
        expected_review = "uncertain_boundary"
    elif (position == "segment" and decision == "continues") or (
        position == "separator_interior" and decision == "starts_document"
    ):
        if separators == "review_conflicts":
            expected_review = "boundary_conflicts_with_separator"
        elif position == "separator_interior":
            expected_notice = "boundary_disagrees_with_separator"
    located_reviews = [r for r in result.review if r.source_page_id == pid]
    assert [r.reason for r in located_reviews] == ([expected_review] if expected_review else [])
    assert [n.reason for n in result.notices if n.source_page_id == pid] == (
        [expected_notice] if expected_notice else []
    )
    ai_actions = [a for a in result.actions if a.boundary is not None]
    assert len(ai_actions) == int(ai)
    for finding in (*located_reviews, *result.notices):
        assert (finding.boundary is None) == (finding.reason == "missing_boundary_observations")
    if result.layout:
        assert len(result.layout.outputs) == (2 if ai else 1)
        assert len(result.layout.exclusions) == int(position in ("segment", "separator_interior"))
    assert isinstance(result, ProposalV2)
    assert load_proposal(result.model_dump_json()) == result


@pytest.mark.parametrize("release", ["review", "automatic"])
def test_release_and_exact_evidence(tmp_path, profile, release):
    path = pdf(tmp_path, 4)
    decisions = ["continues", "starts_document", "continues", "starts_document"]
    boundaries = boundary_set(path, decisions)
    selected = policy(release=release)
    result = run(path, profile, decisions, release=release)
    assert result.boundary_policy_sha256 == digest(selected)
    assert result.inputs[0].boundary_sha256 == digest(boundaries)
    ai = [a for a in result.actions if a.boundary]
    assert [a.source_page_id for a in ai] == ["input-1:page:2", "input-1:page:4"]
    for action, record in zip(ai, boundaries.boundaries[1::2], strict=True):
        assert action.boundary == BoundaryEvidence(record=record, producer=PRODUCER)
        assert action.evidence == ()
        assert (
            action.reason == f"AI boundary; confidence 0.93; policy sha256:{digest(selected)[:12]}"
        )
    assert [r.reason for r in result.review] == (
        ["ai_split_requires_review"] * 2 if release == "review" else []
    )
    assert (result.layout is None) == (release == "review")
    assert (result.status == "ready") == (release == "automatic")
    invalid = result.model_dump(mode="json")
    invalid["status"] = "review_required" if release == "automatic" else "ready"
    with pytest.raises(ValidationError):
        ProposalV2.model_validate_json(json.dumps(invalid))


def test_coverage_includes_separator_before_separator_logic(tmp_path, profile):
    path = pdf(tmp_path, 3)
    result = run(
        path,
        profile,
        [None, "continues", "continues"],
        codes=[(SEPARATOR_VALUE,), (), ()],
        separators="authoritative",
    )
    assert [(r.reason, r.source_page_id) for r in result.review] == [
        ("missing_boundary_observations", "input-1:page:1")
    ]
    assert result.review[0].boundary is None
    assert result.layout is None
    assert result.actions[0].operation == "exclude"


def test_multi_input_and_policy_requirement(tmp_path, profile):
    path = pdf(tmp_path, 3)
    obs = observations(path, profile, [(), (), ()])
    boundaries = boundary_set(path, ["continues", "starts_document", "continues"])
    with pytest.raises(CaptureError, match="require"):
        propose([path], [obs], profile, boundary_sets=[boundaries])
    for sets in ([], [boundaries, boundaries]):
        with pytest.raises(CaptureError, match="one boundary set"):
            propose([path], [obs], profile, boundary_policy=policy(), boundary_sets=sets)
    result = propose(
        [path, path],
        [obs, obs],
        profile,
        boundary_policy=policy(),
        boundary_sets=[boundaries, boundaries],
    )
    assert [o.pages for o in result.layout.outputs] == [
        ("1:1",),
        ("1:2", "1:3"),
        ("2:1",),
        ("2:2", "2:3"),
    ]
    assert result.inputs[0].boundary_sha256 == result.inputs[1].boundary_sha256
    assert isinstance(propose([path], [obs], profile), Proposal)


@pytest.mark.parametrize("failure", ["hash", "unknown", "duplicate", "order", "producer"])
def test_reject_foreign_evidence_never_echoes(tmp_path, profile, failure):
    path = pdf(tmp_path, 3)
    boundaries = boundary_set(path, ["continues"] * 3)
    records = boundaries.boundaries
    changes = {
        "hash": {"source_sha256": "0" * 64},
        "unknown": {
            "boundaries": (records[0].model_copy(update={"source_page_id": "PRIVATE_CONTENT"}),)
        },
        "duplicate": {"boundaries": (records[0], records[0])},
        "order": {"boundaries": records[::-1]},
        "producer": {
            "producer": PRODUCER.model_copy(update={"prompt_revision": "PRIVATE_CONTENT"})
        },
    }
    with pytest.raises(CaptureError) as error:
        propose(
            [path],
            [observations(path, profile, [()] * 3)],
            profile,
            boundary_policy=policy(),
            boundary_sets=[boundaries.model_copy(update=changes[failure])],
        )
    assert "PRIVATE_CONTENT" not in str(error.value)
    assert records[0].source_page_id not in str(error.value)


def test_output_limit_and_threshold_equality(tmp_path, profile):
    path = pdf(tmp_path, 101)
    with pytest.raises(CaptureError, match="100 output"):
        run(path, profile, ["starts_document"] * 101, confidence=0.8)


def test_geometry_suffixes_and_separator_exclusions_unchanged(tmp_path):
    from iceshelf_capture.models_recognition import CodeRules, GeometryRules, RecognitionProfile
    from tests.test_deskew_proposals import proposal_pdf, skewed_separator_set
    from tests.test_orientation_proposals import evidence

    profile = RecognitionProfile(
        name="geometry",
        revision=1,
        geometry=GeometryRules(),
        codes=CodeRules(symbologies=("QRCode",), separator_values=(SEPARATOR_VALUE,)),
    )
    path = proposal_pdf(tmp_path)
    obs = skewed_separator_set(path, profile, document_skew=2.5)
    rotations = evidence(path, profile, [(180, 15.0), (180, 15.0)])
    turned = tuple(
        o.model_copy(
            update={"text_source": o.text_source.model_copy(update={"orientation_applied": 180})}
        )
        if o.text_source
        else o
        for o in obs.observations
    )
    obs = obs.model_copy(update={"observations": turned + rotations.observations})
    baseline = propose([path], [obs], profile)
    result = propose(
        [path],
        [obs],
        profile,
        boundary_policy=policy(separators="authoritative"),
        boundary_sets=[boundary_set(path, ["undecided", "starts_document"])],
    )
    assert result.layout == baseline.layout
    assert result.layout.outputs[0].pages == ("1:2@180~2.50",)
    assert result.layout.exclusions[0].page == "1:1"


@pytest.mark.parametrize("field", ["engine", "engine_version", "provider", "prompt_revision"])
def test_producer_approval_is_exact_and_can_select_any_member(tmp_path, profile, field):
    path = pdf(tmp_path, 2)
    other = PRODUCER.model_copy(update={field: "different"})
    boundaries = boundary_set(path, ["continues", "starts_document"], producer=other)
    obs = observations(path, profile, [(), ()])
    with pytest.raises(CaptureError, match="producer mismatch"):
        propose([path], [obs], profile, boundary_policy=policy(), boundary_sets=[boundaries])
    result = propose(
        [path],
        [obs],
        profile,
        boundary_policy=policy(approved=(PRODUCER, other)),
        boundary_sets=[boundaries],
    )
    assert result.status == "ready"
    assert result.actions[-1].boundary.producer == other


@pytest.mark.parametrize("release", ["review", "automatic"])
def test_later_separator_still_controls_earlier_interior(tmp_path, profile, release):
    path = pdf(tmp_path, 4)
    result = run(
        path,
        profile,
        ["continues", "starts_document", "undecided", "starts_document"],
        codes=[(), (), (SEPARATOR_VALUE,), ()],
        separators="authoritative",
        release=release,
    )
    assert result.status == "ready"
    assert [output.pages for output in result.layout.outputs] == [("1:1", "1:2"), ("1:4",)]
    assert result.notices[0].reason == "boundary_disagrees_with_separator"
    assert result.notices[0].boundary.record.decision == "starts_document"
    assert not any(action.boundary for action in result.actions)


def test_boundary_finding_copy_forbidden_on_other_reasons(tmp_path, profile):
    path = pdf(tmp_path, 2)
    result = run(path, profile, ["continues", "undecided"])
    invalid = result.model_dump(mode="json")
    invalid["review"][0]["reason"] = "missing_boundary_observations"
    with pytest.raises(ValidationError):
        ProposalV2.model_validate_json(json.dumps(invalid))
    invalid["review"][0]["reason"] = "uncertain_skew"
    with pytest.raises(ValidationError):
        ProposalV2.model_validate_json(json.dumps(invalid))
