"""Pre-change canonical bytes/hashes from the existing deskew fixture, pinned on base."""

from pathlib import Path

import pytest

from iceshelf_capture.models_proposal import Proposal, ProposalV2, load_proposal
from iceshelf_capture.models_recognition import CodeRules, RecognitionProfile, profile_digest
from iceshelf_capture.proposals import propose
from iceshelf_capture.publication import canonical_json, sha256
from tests.test_boundary_models import boundary_set, policy
from tests.test_deskew_proposals import observation_set, proposal_pdf
from tests.test_proposals import observations

GOLDENS = Path(__file__).parent / "fixtures" / "boundary_compat"
HASHES = {
    "profile": "936873889798e582c83eac2021f6dba5675c8b2ccca1f023c9b4df7d0f8a2f2b",
    "observations": "acdd159072b4848656163623df5d250e4eac05ccbccd6da3afac60b7bbc00028",
    "observation": "798a05f8eced7bd2b26300575b907a5ea5fab4333b2de733b4a6ed0df7338301",
    "proposal": "0157e5892ed6d51ca1ee2e1c9a5c425d5751b7b18c45f2059563746ac0dd0ff5",
}


def test_previous_release_byte_identity(tmp_path):
    path = proposal_pdf(tmp_path)
    profile = RecognitionProfile(
        name="skew-profile", revision=1, codes=CodeRules(symbologies=("QRCode",))
    )
    obs = observation_set(path, profile, pages_with_skew={1: -1.25})
    result = propose([path], [obs], profile)
    assert type(result) is Proposal
    assert result.schema_version == "proposal/1"
    assert load_proposal(result.model_dump_json()) == result
    models = {
        "profile": profile,
        "observations": obs,
        "observation": obs.observations[0],
        "proposal": result,
    }
    for name, model in models.items():
        encoded = canonical_json(model.model_dump(mode="json"))
        assert encoded + b"\n" == (GOLDENS / f"{name}.json").read_bytes()
        assert sha256(encoded) == HASHES[name]
    assert profile_digest(profile) == HASHES["profile"]
    assert result.profile_sha256 == HASHES["profile"]
    assert result.inputs[0].observation_sha256 == HASHES["observations"]


@pytest.mark.parametrize(
    ("name", "expected_hash"),
    [
        ("plain", "d7f522caf9127e6c1f4930826a8e584603d198b8d104b3c113815f1af537a2e1"),
        ("separator", "1ce92222aedb71becd67d03fa6f27c7d1d3026dc099c89fa1e5e10a74d907e71"),
        ("review", "877c9b537599aa31e647326f584f9110d9338c041199e29634a54bfac2e525de"),
    ],
)
def test_additional_v1_paths_pinned_from_base(tmp_path, name, expected_hash):
    path = proposal_pdf(tmp_path)
    profile = RecognitionProfile(
        name="skew-profile",
        revision=1,
        codes=CodeRules(symbologies=("QRCode",), separator_values=("SPCAP:SEP:v2",)),
    )
    sets = {
        "plain": [observation_set(path, profile, pages_with_skew={})],
        "separator": [observations(path, profile, [("SPCAP:SEP:v2",), ()])],
        "review": [],
    }
    result = propose([path], sets[name], profile)
    assert type(result) is Proposal and result.schema_version == "proposal/1"
    encoded = canonical_json(result.model_dump(mode="json"))
    assert sha256(encoded) == expected_hash
    assert encoded + b"\n" == (GOLDENS / f"proposal-{name}.json").read_bytes()


def test_v2_golden_nested_roundtrip(tmp_path):
    path = proposal_pdf(tmp_path)
    profile = RecognitionProfile(
        name="skew-profile", revision=1, codes=CodeRules(symbologies=("QRCode",))
    )
    obs = observation_set(path, profile, pages_with_skew={1: -1.25})
    result = propose(
        [path],
        [obs],
        profile,
        boundary_policy=policy(),
        boundary_sets=[boundary_set(path, ["continues", "starts_document"])],
    )
    assert type(result) is ProposalV2
    assert load_proposal(result.model_dump_json()) == result
    assert (
        canonical_json(result.model_dump(mode="json")) + b"\n"
        == (GOLDENS / "proposal-v2.json").read_bytes()
    )
    assert result.layout.outputs[0].pages == ("1:1~-1.25",)
    assert result.layout.outputs[1].pages == ("1:2",)
