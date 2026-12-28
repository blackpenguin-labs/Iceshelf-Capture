"""Orientation uncertainty must only block a proposed nonzero change."""

import pytest

from iceshelf_capture.models_observation import Engine, Observation
from iceshelf_capture.models_recognition import GeometryRules
from iceshelf_capture.proposals import propose
from tests.rasters import LETTER
from tests.test_proposals import observations, pdf
from tests.test_proposals import profile as _separator_profile

separator_profile = _separator_profile


def evidence(path, policy, candidates, *, separator=False):
    codes = [("SPCAP:SEPARATOR:1",) if separator and n == 0 else () for n in range(len(candidates))]
    obs = observations(path, policy, codes)
    items = list(obs.observations)
    for n, (degrees, confidence) in enumerate(candidates, 1):
        items.append(
            Observation(
                kind="orientation",
                source_page_id=f"sha256:{obs.source_sha256}:page:{n}",
                source_sha256=obs.source_sha256,
                profile=obs.profile,
                engine=Engine(name="synthetic", version="1"),
                raster=LETTER,
                orientation_degrees=degrees,
                orientation_confidence=confidence,
                review=("Uncertain OSD",) if confidence is None or confidence < 10 else (),
            )
        )
    return obs.model_copy(update={"observations": tuple(items)})


def test_sparse_upright_and_blank_keep_confident_rotation(tmp_path, separator_profile):
    policy = separator_profile.model_copy(update={"geometry": GeometryRules()})
    path = pdf(tmp_path, 3)
    obs = evidence(path, policy, [(180, 15.0), (0, 3.0), (None, None)])
    result = propose([path], [obs], policy)
    assert result.layout is not None
    assert result.layout.outputs[0].pages == ("1:1@180", "1:2", "1:3")
    assert len(result.notices) == 2
    assert all(n.reason == "uncertain_orientation" for n in result.notices)
    assert obs.observations[-1].review  # Observation review is retained.


def test_subthreshold_90_still_blocks(tmp_path, separator_profile):
    policy = separator_profile.model_copy(update={"geometry": GeometryRules()})
    path = pdf(tmp_path, 1)
    result = propose([path], [evidence(path, policy, [(90, 3.0)])], policy)
    assert result.layout is None
    assert result.review[0].reason == "uncertain_orientation"


@pytest.mark.parametrize("candidate", [(None, None), (90, 3.0)])
def test_excluded_separator_never_blocks_orientation(tmp_path, separator_profile, candidate):
    from corpus.testpack import SEPARATOR_VALUE

    policy = separator_profile.model_copy(update={"geometry": GeometryRules()})
    path = pdf(tmp_path, 2)
    obs = evidence(path, policy, [candidate, (180, 15.0)])
    code = Observation(
        kind="code",
        source_page_id=f"sha256:{obs.source_sha256}:page:1",
        source_sha256=obs.source_sha256,
        profile=obs.profile,
        engine=Engine(name="synthetic", version="1"),
        value=SEPARATOR_VALUE,
        symbology="QRCode",
        location=((1.0, 1.0), (2.0, 1.0), (2.0, 2.0), (1.0, 2.0)),
    )
    obs = obs.model_copy(update={"observations": (*obs.observations, code)})
    result = propose([path], [obs], policy)
    assert result.layout.outputs[0].pages == ("1:2@180",)
    assert result.layout.exclusions[0].page == "1:1"
    assert not result.review
