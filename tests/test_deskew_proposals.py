"""Deskew proposal rules: skew observations become layout/2 ~DEG suffixes (#12)."""

from pathlib import Path

import pikepdf
import pytest

from iceshelf_capture import deskew_proposals
from iceshelf_capture.deskew_proposals import page_suffix
from iceshelf_capture.models_batch import Layout, LayoutV2
from iceshelf_capture.models_observation import (
    Engine,
    Observation,
    ObservationSet,
    ProfileRef,
    TextSource,
)
from iceshelf_capture.models_proposal import Proposal, ProposalReview
from iceshelf_capture.models_recognition import CodeRules, RecognitionProfile, profile_digest
from iceshelf_capture.proposals import propose
from iceshelf_capture.publication import sha256
from tests.rasters import LETTER

ENGINE = Engine(name="synthetic-skew", version="1")


def text_source(kind, *, decision="ocr", status="complete"):
    if kind == "incomplete":
        source = TextSource(
            page_class=None,
            character_count=None,
            image_coverage=None,
            decision="ocr",
            status="incomplete",
        )
    else:
        measured = {
            "scanned": ("ocr", "complete", 0, 1.0),
            "hybrid": ("ocr", "complete", 100, 0.8),
            "native": ("text_layer", "not_required", 520, 0.1),
            "empty": ("text_layer", "not_required", 0, 0.1),
        }[kind]
        source = TextSource(
            page_class=kind,
            character_count=measured[2],
            image_coverage=measured[3],
            decision=measured[0],
            status=measured[1],
        )
    return Observation(
        kind="text_source",
        source_page_id="sha256:0" * 7 + ":page:1",
        source_sha256="0" * 64,
        engine=ENGINE,
        text_source=source,
    )


def skew(degrees, *, review=(), with_angle=True):
    return Observation(
        kind="skew",
        source_page_id="sha256:0" * 7 + ":page:1",
        source_sha256="0" * 64,
        engine=ENGINE,
        skew_degrees=(degrees if with_angle else None),
        review=review,
    )


@pytest.mark.parametrize(
    ("page_class", "expect"),
    [("scanned", "~2.50"), ("hybrid", "~2.50"), ("native", ""), ("empty", "")],
)
def test_suffix_only_on_raster_pages(page_class, expect):
    assert page_suffix((text_source(page_class), skew(2.5))) == expect


@pytest.mark.parametrize(
    "observations",
    [
        (text_source("scanned"), skew(0.1)),  # below the minimum worth correcting
        (text_source("scanned"), skew(10.5)),  # beyond the layout/2 cap
        (text_source("scanned"), skew(2.5, review=("skew estimate unreliable",))),
        (text_source("scanned"), skew(2.5, with_angle=False)),
        (text_source("scanned"),),  # no skew observation at all
        (skew(2.5),),  # no text_source observation: class unknown
        (text_source("incomplete"), skew(2.5)),
        (text_source("scanned"), skew(2.0), skew(2.3)),  # conflicting skew observations
    ],
)
def test_no_suffix_without_clear_evidence(observations):
    assert page_suffix(observations) == ""


def test_agreeing_observations_and_bounds():
    assert page_suffix((text_source("scanned"), skew(2.51), skew(2.52))) == "~2.51"
    assert page_suffix((text_source("scanned"), skew(-0.3))) == "~-0.30"
    assert page_suffix((text_source("scanned"), skew(-10.0))) == "~-10.00"
    assert page_suffix((text_source("scanned"), skew(10.5)), maximum=12.0) == ""
    assert page_suffix((text_source("scanned"), skew(0.2)), minimum=0.2) == "~0.20"


def test_mixed_uncertain_evidence_means_no_suffix_and_review():
    # A usable angle next to uncertain evidence (reviewed or angle-less) must not
    # quietly win: no suffix plus a review item, decided and documented as blocking.
    from iceshelf_capture.deskew_proposals import page_evidence, page_skew_uncertain

    reviewed = skew(2.5, review=("skew estimate unreliable",))
    angle_less = skew(None, with_angle=False)
    for extra in (reviewed, angle_less):
        observations = (text_source("scanned"), skew(2.5), extra)
        assert page_evidence(observations) == ("", True)
        assert page_skew_uncertain(observations)
    # Conflicting usable angles are uncertain evidence too.
    conflicting = (text_source("scanned"), skew(2.0), skew(2.3))
    assert page_evidence(conflicting) == ("", True)
    # Agreeing evidence stays confident, and skew on a non-raster page is irrelevant.
    assert page_evidence((text_source("scanned"), skew(2.51), skew(2.52))) == ("~2.51", False)
    assert page_evidence((text_source("native"), skew(2.5), reviewed)) == ("", False)


def test_propose_blocks_on_uncertain_skew_evidence(tmp_path):
    profile = RecognitionProfile(
        name="skew-profile", revision=1, codes=CodeRules(symbologies=("QRCode",))
    )
    path = proposal_pdf(tmp_path)
    digest = sha256(path.read_bytes())
    ref = ProfileRef(name=profile.name, revision=profile.revision)

    def observation(page_number, kind, **fields):
        return Observation(
            kind=kind,
            source_page_id=f"sha256:{digest}:page:{page_number}",
            source_sha256=digest,
            profile=ref,
            engine=ENGINE,
            raster=LETTER,
            **fields,
        )

    observed = ObservationSet(
        operation="recognize",
        source_sha256=digest,
        profile=ref,
        profile_sha256=profile_digest(profile),
        pages=(1, 2),
        observations=(
            observation(
                1,
                "text_source",
                text_source=TextSource(
                    page_class="scanned",
                    character_count=0,
                    image_coverage=1.0,
                    decision="ocr",
                    status="complete",
                ),
            ),
            observation(1, "skew", skew_degrees=2.5),
            observation(1, "skew", skew_degrees=None, review=("no text lines",)),
            observation(
                2,
                "text_source",
                text_source=TextSource(
                    page_class="scanned",
                    character_count=0,
                    image_coverage=1.0,
                    decision="ocr",
                    status="complete",
                ),
            ),
        ),
    )
    result = propose([path], [observed], profile)
    assert result.status == "review_required"
    assert result.layout is None
    assert result.review == (
        ProposalReview(reason="uncertain_skew", source_page_id="input-1:page:1"),
    )


def skewed_separator_set(path, profile, *, document_skew=None):
    """A separator page (also skewed) followed by an ordinary document page."""
    digest = sha256(path.read_bytes())
    ref = ProfileRef(name=profile.name, revision=profile.revision)

    def observation(page_number, kind, **fields):
        return Observation(
            kind=kind,
            source_page_id=f"sha256:{digest}:page:{page_number}",
            source_sha256=digest,
            profile=ref,
            engine=ENGINE,
            raster=LETTER,
            **fields,
        )

    def scanned(number):
        return observation(
            number,
            "text_source",
            text_source=TextSource(
                page_class="scanned",
                character_count=0,
                image_coverage=1.0,
                decision="ocr",
                status="complete",
            ),
        )

    items = [
        scanned(1),
        observation(1, "code", value="SPCAP:SEP:v2", symbology="QRCode"),
        observation(1, "skew", skew_degrees=2.5),
        scanned(2),
    ]
    if document_skew is not None:
        items.append(observation(2, "skew", skew_degrees=document_skew))
    return ObservationSet(
        operation="recognize",
        source_sha256=digest,
        profile=ref,
        profile_sha256=profile_digest(profile),
        pages=(1, 2),
        observations=tuple(items),
    )


def test_skewed_separator_keeps_a_bare_exclusion_reference(tmp_path):
    # The exclusion must stay on the bare K:P reference (the layout schema requires
    # it); the deskew suffix belongs to retained output occurrences only, and only a
    # retained deskew makes the layout a layout/2.
    profile = RecognitionProfile(
        name="skew-profile",
        revision=1,
        codes=CodeRules(
            symbologies=("QRCode",),
            separator_values=("SPCAP:SEP:v2",),
            separator_symbologies=("QRCode",),
        ),
    )
    path = proposal_pdf(tmp_path)
    observed = skewed_separator_set(path, profile)
    result = propose([path], [observed], profile)
    assert result.status == "ready"
    assert result.layout.schema_version == "layout/1"
    assert result.layout.exclusions[0].page == "1:1"
    assert result.layout.outputs[0].pages == ("1:2",)

    # A skewed document page after the skewed separator keeps its suffix and upgrades
    # the layout to layout/2; the exclusion stays bare.
    observed = skewed_separator_set(path, profile, document_skew=2.5)
    result = propose([path], [observed], profile)
    assert result.status == "ready"
    assert result.layout.schema_version == "layout/2"
    assert result.layout.exclusions[0].page == "1:1"
    assert result.layout.outputs[0].pages == ("1:2~2.50",)


def test_proposal_layout_round_trips_for_both_versions(tmp_path):
    # Proposal.layout is a schema-discriminated union: a serialized proposal reloads
    # with its layout version intact (a plain Layout field would reject layout/2).
    profile = RecognitionProfile(
        name="skew-profile", revision=1, codes=CodeRules(symbologies=("QRCode",))
    )
    path = proposal_pdf(tmp_path)
    plain = observation_set(path, profile, pages_with_skew={})
    reloaded = Proposal.model_validate_json(propose([path], [plain], profile).model_dump_json())
    assert reloaded.layout is not None
    assert reloaded.layout.schema_version == "layout/1"
    assert isinstance(reloaded.layout, Layout)

    skewed = observation_set(path, profile, pages_with_skew={1: -1.25})
    reloaded = Proposal.model_validate_json(propose([path], [skewed], profile).model_dump_json())
    assert reloaded.layout is not None
    assert reloaded.layout.schema_version == "layout/2"
    assert isinstance(reloaded.layout, LayoutV2)
    assert reloaded.layout.outputs[0].pages == ("1:1~-1.25", "1:2")

    # A review-blocked proposal serializes and reloads without a layout.
    blocked = Proposal.model_validate_json(propose([path], [], profile).model_dump_json())
    assert blocked.status == "review_required" and blocked.layout is None


def test_high_precision_angles_are_quantized_not_crashing():
    # A detector may report more than the two decimals the layout suffix carries; the
    # angle is quantized deliberately (round-half-even on the binary double: 0.305 is
    # stored just below 0.305 and becomes 0.30, 2.345 just above and becomes 2.35) and
    # the result is validated, never raised out of the CLI.
    assert deskew_proposals.quantize_degrees(0.305) == 0.30
    assert deskew_proposals.quantize_degrees(0.315) == 0.32
    assert deskew_proposals.quantize_degrees(-2.345) == -2.35
    assert page_suffix((text_source("scanned"), skew(2.345))) == "~2.35"
    assert page_suffix((text_source("scanned"), skew(-2.345))) == "~-2.35"
    assert page_suffix((text_source("scanned"), skew(0.305))) == "~0.30"
    # Boundary values around the 0.3 minimum and the 10 cap.
    assert page_suffix((text_source("scanned"), skew(0.294))) == ""
    assert page_suffix((text_source("scanned"), skew(0.296))) == "~0.30"
    assert page_suffix((text_source("scanned"), skew(10.004))) == "~10.00"
    assert page_suffix((text_source("scanned"), skew(10.006))) == ""
    # An angle quantizing to exactly zero is not a deskew.
    assert page_suffix((text_source("scanned"), skew(0.004))) == ""


def test_propose_quantizes_high_precision_skew(tmp_path):
    profile = RecognitionProfile(
        name="skew-profile", revision=1, codes=CodeRules(symbologies=("QRCode",))
    )
    path = proposal_pdf(tmp_path)
    observed = observation_set(path, profile, pages_with_skew={1: 2.345})
    result = propose([path], [observed], profile)
    assert result.status == "ready"
    assert result.layout.schema_version == "layout/2"
    assert result.layout.outputs[0].pages == ("1:1~2.35", "1:2")


def proposal_pdf(tmp_path: Path) -> Path:
    path = tmp_path / "scan.pdf"
    with pikepdf.Pdf.new() as document:
        for _ in range(2):
            document.add_blank_page(page_size=(200, 300))
        document.save(path, deterministic_id=True)
    return path


def observation_set(path: Path, profile, *, pages_with_skew):
    digest = sha256(path.read_bytes())
    ref = ProfileRef(name=profile.name, revision=profile.revision)
    items = []
    for number in range(1, 3):
        items.append(
            Observation(
                kind="text_source",
                source_page_id=f"sha256:{digest}:page:{number}",
                source_sha256=digest,
                profile=ref,
                engine=ENGINE,
                raster=LETTER,
                text_source=TextSource(
                    page_class="scanned",
                    character_count=0,
                    image_coverage=1.0,
                    decision="ocr",
                    status="complete",
                ),
            )
        )
        if number in pages_with_skew:
            items.append(
                Observation(
                    kind="skew",
                    source_page_id=f"sha256:{digest}:page:{number}",
                    source_sha256=digest,
                    profile=ref,
                    engine=ENGINE,
                    raster=LETTER,
                    skew_degrees=pages_with_skew[number],
                )
            )
    return ObservationSet(
        operation="recognize",
        source_sha256=digest,
        profile=ref,
        profile_sha256=profile_digest(profile),
        pages=(1, 2),
        observations=tuple(items),
    )


def test_propose_emits_layout_2_only_with_deskew(tmp_path):
    profile = RecognitionProfile(
        name="skew-profile", revision=1, codes=CodeRules(symbologies=("QRCode",))
    )
    path = proposal_pdf(tmp_path)
    plain = observation_set(path, profile, pages_with_skew={})
    result = propose([path], [plain], profile)
    assert result.status == "ready"
    assert result.layout.schema_version == "layout/1"
    assert result.layout.outputs[0].pages == ("1:1", "1:2")

    skewed = observation_set(path, profile, pages_with_skew={1: -1.25})
    result = propose([path], [skewed], profile)
    assert result.status == "ready"
    assert result.layout.schema_version == "layout/2"
    assert result.layout.outputs[0].pages == ("1:1~-1.25", "1:2")
    assert deskew_proposals.MIN_DESKEW_DEGREES == 0.3
