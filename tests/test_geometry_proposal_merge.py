"""Skew evidence from #12a detection in #12b proposals: what blocks and what is a notice."""

from test_deskew_proposals import ENGINE, proposal_pdf, skew, text_source

from iceshelf_capture.deskew_proposals import (
    page_skew_notice,
    page_skew_uncertain,
    page_suffix,
)
from iceshelf_capture.models_observation import (
    Observation,
    ObservationSet,
    ProfileRef,
    TextSource,
)
from iceshelf_capture.models_proposal import ProposalNotice, ProposalReview
from iceshelf_capture.models_recognition import CodeRules, RecognitionProfile, profile_digest
from iceshelf_capture.proposals import propose
from iceshelf_capture.publication import sha256
from tests.rasters import LETTER

NO_LINES = ("No text lines for skew measurement",)


def test_angle_less_skew_alone_is_a_notice_not_a_review():
    # #12a records sparse pages (separators, blank pages) as angle-less reviewed skew.
    observations = (text_source("scanned"), skew(None, with_angle=False, review=NO_LINES))
    assert page_suffix(observations) == ""
    assert not page_skew_uncertain(observations)
    assert page_skew_notice(observations)
    # Native pages are irrelevant either way.
    native = (text_source("native"), skew(None, with_angle=False, review=NO_LINES))
    assert not page_skew_notice(native)


def test_a_reviewed_measured_angle_still_blocks():
    # #12a marks angles beyond max_skew_degrees with a review reason.
    beyond = (text_source("scanned"), skew(7.5, review=("Skew exceeds the profile maximum",)))
    assert page_suffix(beyond) == ""
    assert page_skew_uncertain(beyond)
    assert not page_skew_notice(beyond)


def _profile():
    return RecognitionProfile(
        name="geometry-merge",
        revision=1,
        codes=CodeRules(
            symbologies=("QRCode",),
            separator_values=("SPCAP:SEP:v2",),
            separator_symbologies=("QRCode",),
        ),
    )


def _observations(path, profile, page_two_skew):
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

    return ObservationSet(
        operation="recognize",
        source_sha256=digest,
        profile=ref,
        profile_sha256=profile_digest(profile),
        pages=(1, 2),
        observations=(
            scanned(1),
            observation(1, "code", value="SPCAP:SEP:v2", symbology="QRCode"),
            observation(1, "skew", skew_degrees=None, review=("uncertain",)),
            scanned(2),
            observation(2, "skew", **page_two_skew),
        ),
    )


def test_sparse_separator_and_blank_page_do_not_block(tmp_path):
    profile = _profile()
    path = proposal_pdf(tmp_path)
    # Separator (page 1) and a blank document page (page 2) both lack a skew angle.
    observed = _observations(path, profile, {"skew_degrees": None, "review": NO_LINES})
    result = propose([path], [observed], profile)
    assert result.status == "ready"
    assert result.layout.outputs[0].pages == ("1:2",)
    assert result.layout.exclusions[0].page == "1:1"
    # The separator is excluded and not evaluated; the blank page yields a notice.
    assert ProposalNotice(reason="uncertain_skew", source_page_id="input-1:page:2") in (
        result.notices
    )
    assert all(item.source_page_id != "input-1:page:1" for item in result.notices)


def test_uncertain_measured_skew_on_a_document_page_blocks(tmp_path):
    profile = _profile()
    path = proposal_pdf(tmp_path)
    observed = _observations(
        path, profile, {"skew_degrees": 7.5, "review": ("Skew exceeds the profile maximum",)}
    )
    result = propose([path], [observed], profile)
    assert result.status == "review_required"
    assert result.review == (
        ProposalReview(reason="uncertain_skew", source_page_id="input-1:page:2"),
    )
