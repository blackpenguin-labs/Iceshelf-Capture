"""Pre-change canonical bytes/hashes from the existing deskew fixture, pinned on base.

The records name a raster since #89; the bytes were pinned again with the code before it.
"""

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
    "observations": "eec37bf9df2cb3ea3c7550d7e029ef9026560f5219949f96037211c4c1e75966",
    "observation": "9362948dcb5eb766a0280e24ccba7cad4730c7154fbcea33468c46300ea26ae2",
    "proposal": "65dd6dad676a2bee8e1947a89194a52d40af71e87b44415eff891ae99ef34585",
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
        ("plain", "860b2f8a668192f9be9dbba0f1f44a15229b9d4c4ad361c1902ecc02f572e1cb"),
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
