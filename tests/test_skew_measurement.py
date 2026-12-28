"""Skew of sparse and strongly turned pages, end to end, and the parent's check of it (#88)."""

import io
import random

import pikepdf
import pytest
from PIL import Image, ImageDraw
from pydantic import ValidationError

from corpus.orientation_pages import pages
from corpus.scansim import Distortion, simulate
from iceshelf_capture.errors import CaptureError, IsolationError
from iceshelf_capture.models_observation import Engine, Observation, SkewComparison
from iceshelf_capture.models_recognition import (
    CodeRules,
    GeometryRules,
    OCRRules,
    OrientationComparisonRules,
    RecognitionProfile,
)
from iceshelf_capture.native_skew import profile_skew
from iceshelf_capture.proposals import propose
from iceshelf_capture.recognition import recognize_pdf
from iceshelf_capture.recognition_geometry import check_geometry, check_stored_skew
from iceshelf_capture.skew_comparison import EXCEEDS_PROFILE, NO_LINES, UNCONFIRMED, decide

PROFILE = RecognitionProfile(
    name="skew-test",
    revision=1,
    dpi=200,
    geometry=GeometryRules(orientation=False),
    ocr=OCRRules(languages=("deu",)),
)


def scanned(tmp_path, kind, skew, **distortion):
    path = tmp_path / f"{kind}-{skew}.pdf"
    path.write_bytes(simulate(pages([kind]), [Distortion(skew_degrees=skew, **distortion)]))
    return path


def skew_of(result):
    return next(o for o in result.observations if o.kind == "skew")


@pytest.mark.tessdata
@pytest.mark.parametrize("skew", [-4, 4])
@pytest.mark.parametrize("kind", ["short", "letter", "numbers"])
def test_a_turned_page_is_measured_in_both_directions(tmp_path, kind, skew):
    path = scanned(tmp_path, kind, skew)
    result = recognize_pdf(path, PROFILE)
    measured = skew_of(result)
    assert measured.skew_degrees == pytest.approx(skew, abs=0.3)
    assert not measured.review
    (reference,) = propose([path], [result], PROFILE).layout.outputs[0].pages
    assert float(reference.partition("~")[2]) == pytest.approx(skew, abs=0.3)


@pytest.mark.tessdata
@pytest.mark.parametrize("kind", ["short", "letter", "numbers"])
def test_a_level_page_stays_level_without_a_notice(tmp_path, kind):
    path = scanned(tmp_path, kind, 0)
    result = recognize_pdf(path, PROFILE)
    assert skew_of(result).skew_degrees == pytest.approx(0, abs=0.2)
    assert not skew_of(result).review
    assert skew_of(result).skew_comparison.layout_degrees == pytest.approx(0, abs=0.2)
    proposed = propose([path], [result], PROFILE)
    assert proposed.layout.outputs[0].pages == ("1:1",) and not proposed.notices


@pytest.mark.tessdata
def test_the_profile_alone_never_blocks_a_proposal(tmp_path):
    path = scanned(tmp_path, "short", -8)
    result = recognize_pdf(path, PROFILE)
    assert skew_of(result).skew_degrees is None
    assert skew_of(result).review == (EXCEEDS_PROFILE,)
    proposed = propose([path], [result], PROFILE)
    assert proposed.layout.outputs[0].pages == ("1:1",) and proposed.notices


def tilted_stamp(degrees):
    """Three level lines and a framed stamp that was put on at an angle."""
    page = Image.new("L", (1654, 2339), 255)
    draw = ImageDraw.Draw(page)
    for row in range(3):
        for word in range(12):
            left = 240 + word * 95
            draw.rectangle((left, 350 + row * 60, left + 70, 372 + row * 60), fill=0)
    stamp = Image.new("L", (700, 160), 255)
    ImageDraw.Draw(stamp).rectangle((5, 5, 694, 154), outline=0, width=8)
    page.paste(stamp.rotate(degrees, expand=True, fillcolor=255), (500, 1200))
    return page


def test_a_second_direction_on_the_page_is_reported_as_a_rival():
    _, _, rival = profile_skew(tilted_stamp(8))
    assert rival >= 0.25
    _, distinctness, rival = profile_skew(tilted_stamp(0))
    assert distinctness > 6 and rival < 0.25


@pytest.mark.parametrize("paper", [255, 200])
def test_an_empty_page_has_no_direction(paper):
    degrees, distinctness, rival = profile_skew(Image.new("L", (1654, 2339), paper))
    assert (degrees, distinctness, rival) == (0.0, 0.0, 0.0)


def test_noise_does_not_look_level():
    # Only the unturned page is not resampled; its sharper noise must not count as text rows.
    noise = Image.frombytes("L", (1100, 1400), random.Random(88).randbytes(1100 * 1400))
    degrees, distinctness, rival = profile_skew(noise)
    found = SkewComparison(
        layout_degrees=None, profile_degrees=degrees, distinctness=distinctness, rival=rival
    )
    assert decide(found, 5.0) == (None, NO_LINES)


@pytest.mark.parametrize("size", [(1, 1), (1, 4000), (4000, 1)])
def test_a_sliver_of_a_page_is_no_error(size):
    degrees, distinctness, rival = profile_skew(Image.new("L", size, 0))
    assert degrees == 0.0 and distinctness >= 0 and 0 <= rival <= 1


@pytest.fixture(scope="module")
def measured_page(tmp_path_factory):
    path = scanned(tmp_path_factory.mktemp("skew"), "short", 4)
    return recognize_pdf(path, PROFILE).observations


def changed(items, **fields):
    return [
        Observation.model_validate(o.model_dump() | fields) if o.kind == "skew" else o
        for o in items
    ]


@pytest.mark.tessdata
def test_the_parent_derives_the_decision_again(measured_page):
    check_geometry(measured_page, PROFILE)
    comparison = skew_of_items(measured_page).skew_comparison.model_dump()
    for fields in (
        {"skew_degrees": 0.0},
        {"skew_degrees": None, "review": (UNCONFIRMED,)},
        {"review": (UNCONFIRMED,)},
        {"skew_comparison": comparison | {"profile_degrees": 3.0}},
        {"skew_comparison": comparison | {"distinctness": 1.0}},
        {"skew_comparison": comparison | {"rival": 0.5}},
    ):
        with pytest.raises(IsolationError):
            check_geometry(changed(measured_page, **fields), PROFILE)


def skew_of_items(items):
    return next(o for o in items if o.kind == "skew")


@pytest.mark.tessdata
@pytest.mark.parametrize(
    "rules",
    [
        GeometryRules(orientation=False),
        GeometryRules(min_orientation_confidence=0),
        GeometryRules(min_orientation_confidence=0, ocr_comparison=OrientationComparisonRules()),
    ],
)
def test_a_stored_set_that_contradicts_its_measurements_is_no_proposal(tmp_path, rules):
    profile = PROFILE.model_copy(update={"geometry": rules})
    path = scanned(tmp_path, "letter", 0)
    result = recognize_pdf(path, profile)
    assert propose([path], [result], profile).layout.outputs[0].pages == ("1:1",)
    altered = result.model_copy(
        update={"observations": tuple(changed(result.observations, skew_degrees=4.0))}
    )
    with pytest.raises(CaptureError, match="evidence contradicts"):
        propose([path], [altered], profile)
    # A set from before the measurements existed has nothing to contradict.
    old = altered.model_copy(
        update={"observations": tuple(changed(altered.observations, skew_comparison=None))}
    )
    assert propose([path], [old], profile).layout.outputs[0].pages == ("1:1~4.00",)


@pytest.mark.tessdata
def test_an_excluded_page_is_held_to_its_measurements_too(tmp_path):
    path = scanned(tmp_path, "letter", 0)
    profile = PROFILE.model_copy(
        update={"codes": CodeRules(symbologies=("QRCode",), separator_values=("SPLIT",))}
    )
    result = recognize_pdf(path, profile)
    sheet = Observation(
        kind="code",
        source_page_id=result.observations[0].source_page_id,
        source_sha256=result.source_sha256,
        profile=result.profile,
        engine=Engine(name="synthetic", version="1"),
        value="SPLIT",
        symbology="QRCode",
        raster=skew_of(result).raster,
        location=((0, 0), (1, 0), (1, 1), (0, 1)),
    )
    result = result.model_copy(update={"observations": (*result.observations, sheet)})
    assert propose([path], [result], profile).actions[0].operation == "exclude"
    altered = result.model_copy(
        update={"observations": tuple(changed(result.observations, skew_degrees=4.0))}
    )
    with pytest.raises(CaptureError, match="evidence contradicts"):
        propose([path], [altered], profile)


@pytest.mark.tessdata
def test_a_measurement_belongs_to_a_page_that_the_stored_set_names(tmp_path):
    path = scanned(tmp_path, "letter", 0)
    result = recognize_pdf(path, PROFILE)
    unnamed = result.model_copy(update={"pages": ()})
    with pytest.raises(CaptureError, match="evidence contradicts"):
        propose([path], [unnamed], PROFILE)
    # Without measurements the page counts as not covered, as before.
    old = tuple(changed(result.observations, skew_comparison=None))
    unnamed = unnamed.model_copy(update={"observations": old})
    assert propose([path], [unnamed], PROFILE).layout is None


@pytest.mark.tessdata
def test_an_unfinished_page_has_no_measurement(measured_page):
    source = next(o for o in measured_page if o.kind == "text_source")
    unfinished = source.text_source.model_copy(update={"status": "incomplete"})
    page = [
        o.model_copy(update={"text_source": unfinished}) if o is source else o
        for o in measured_page
        if o.kind != "ocr_text"
    ]
    nothing = SkewComparison(layout_degrees=None, profile_degrees=0, distinctness=0, rival=1)
    unsure = changed(page, skew_comparison=nothing, skew_degrees=None, review=(NO_LINES,))
    for items in (page, changed(page, skew_comparison=None), unsure):
        with pytest.raises(IsolationError):
            check_stored_skew(items, PROFILE)
    check_stored_skew(changed(measured_page, **skew_of_items(unsure).model_dump()), PROFILE)
    with pytest.raises(IsolationError):
        check_geometry(page, PROFILE, stored=True)
    check_stored_skew(changed(page, skew_comparison=None, skew_degrees=None), PROFILE)


@pytest.mark.tessdata
def test_only_a_skew_observation_carries_the_measurements(measured_page):
    source = next(o for o in measured_page if o.kind == "text_source")
    comparison = skew_of_items(measured_page).skew_comparison
    with pytest.raises(ValidationError, match="skew comparison"):
        Observation.model_validate(source.model_dump() | {"skew_comparison": comparison})


@pytest.mark.tessdata
def test_a_stored_page_has_one_skew_and_only_when_the_profile_measures_it(measured_page):
    check_stored_skew(measured_page, PROFILE)
    with pytest.raises(IsolationError):
        check_stored_skew([*measured_page, skew_of_items(measured_page)], PROFILE)
    for geometry in (None, PROFILE.geometry.model_copy(update={"skew": False})):
        with pytest.raises(IsolationError):
            check_stored_skew(measured_page, PROFILE.model_copy(update={"geometry": geometry}))


@pytest.mark.tessdata
def test_only_a_stored_set_may_lack_the_measurements(measured_page):
    old = changed(measured_page, skew_comparison=None)
    check_geometry(old, PROFILE, stored=True)
    with pytest.raises(IsolationError):
        check_geometry(old, PROFILE)


@pytest.mark.tessdata
def test_an_unknown_orientation_has_no_skew_measurement(tmp_path):
    policy = PROFILE.model_copy(update={"geometry": GeometryRules()})
    path = tmp_path / "blank.pdf"
    with pikepdf.Pdf.new() as pdf:
        pdf.add_blank_page()
        stream = io.BytesIO()
        pdf.save(stream)
    path.write_bytes(stream.getvalue())
    items = recognize_pdf(path, policy).observations
    assert skew_of_items(items).skew_comparison is None
    check_geometry(items, policy)
    comparison = {
        "layout_degrees": None,
        "profile_degrees": 0.0,
        "distinctness": 0.0,
        "rival": 0.0,
    }
    # Also with the review that these measurements would have: there was nothing to measure.
    for fields in ({}, {"review": (NO_LINES,)}):
        with pytest.raises(IsolationError):
            check_geometry(changed(items, skew_comparison=comparison, **fields), policy)
