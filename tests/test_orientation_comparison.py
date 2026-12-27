"""The pure rule that decides an uncertain orientation from OCR readings (#85)."""

import pytest
from pydantic import ValidationError

from corpus.eval_orientation import judged, summarize
from iceshelf_capture import orientation_comparison as comparison
from iceshelf_capture.errors import CaptureError, IsolationError
from iceshelf_capture.geometry import RasterGeometry, original_pixel, quad_to_points
from iceshelf_capture.models_observation import (
    Engine,
    Observation,
    OrientationComparison,
    OrientationReading,
    TextSource,
)
from iceshelf_capture.models_recognition import (
    GeometryRules,
    OCRRules,
    OrientationComparisonRules,
    RecognitionProfile,
    profile_digest,
)
from iceshelf_capture.ocr_limits import MAX_PAGE_TEXT, OVERFLOW
from iceshelf_capture.proposals import propose
from iceshelf_capture.recognition_cache import reusable
from iceshelf_capture.recognition_geometry import check_geometry
from tests.test_proposals import observations, pdf
from tests.test_proposals import profile as _separator_profile

separator_profile = _separator_profile
RULES = OrientationComparisonRules(min_characters=20, min_confidence=0.75, min_difference=0.3)
REVIEW = ("Orientation unknown or below minimum OSD confidence",)


def reading(degrees, characters=100, confidence=0.9, crosswise=0, truncated=False):
    return OrientationReading(
        degrees=degrees,
        characters=characters,
        crosswise_characters=crosswise,
        confidence=confidence if characters else None,
        truncated=truncated,
    )


def profile(**geometry):
    return RecognitionProfile(
        name="comparison",
        revision=1,
        ocr=OCRRules(languages=("deu",)),
        geometry=GeometryRules(skew=False, **geometry),
    )


def test_a_reading_separates_upright_and_crosswise_lines():
    found = comparison.measure(
        90,
        (
            ("abc 12,-", (0, 0, 80, 10), 0.9),
            ("x", (0, 20, 8, 30), 0.4),  # taller than wide: counts as crosswise
            ("quer", (0, 40, 10, 90), 0.2),
            (" - ", (0, 60, 30, 65), 0.1),  # no letter or digit: no evidence
        ),
    )
    assert found == OrientationReading(
        degrees=90, characters=5, crosswise_characters=5, confidence=0.9
    )
    assert comparison.measure(0, ()).confidence is None


@pytest.mark.parametrize(
    "first, turns",
    [
        (reading(0, 100), (0, 180)),
        (reading(0, 20, crosswise=80), (0, 90, 270)),
        (reading(0, 19), (0,)),
        (reading(0, 0), (0,)),
        (reading(0, 10, crosswise=10), (0, 180)),
        (reading(0, 100, truncated=True), (0,)),
    ],
)
def test_the_first_reading_names_the_turns_to_compare(first, turns):
    assert comparison.turns_to_read(first, RULES) == turns


@pytest.mark.parametrize(
    "readings, decided",
    [
        ((reading(0, 95, 0.3), reading(180, 100, 0.95)), 180),
        ((reading(0, 100, 0.95), reading(180, 95, 0.3)), 0),
        ((reading(0, 0, None, 100), reading(90, 100, 0.95), reading(270, 90, 0.3)), 90),
        ((reading(0, 0, None, 100), reading(90, 90, 0.3), reading(270, 100, 0.95)), 270),
        # Limits: equal to the limit passes, below it stays undecided.
        ((reading(0, 20, 0.3), reading(180, 20, 0.75)), 180),
        ((reading(0, 20, 0.3), reading(180, 19, 0.95)), None),
        ((reading(0, 100, 0.3), reading(180, 100, 0.74)), None),
        ((reading(0, 100, 0.5), reading(180, 100, 0.75)), None),
        ((reading(0, 95, 0.3), reading(180, 100, 0.95, 50)), 180),
        # Digits that read both ways round.
        ((reading(0, 100, 0.85), reading(180, 100, 0.96)), None),
        # The other direction found almost no text, so there is nothing to compare.
        ((reading(0, 40, 0.3), reading(180, 100, 0.95)), None),
        ((reading(0, 100, 0.95), reading(180, 0)), None),
        # Too much text across the winning direction.
        ((reading(0, 95, 0.3), reading(180, 100, 0.95, 51)), None),
        ((reading(0, 19),), None),
        # Exactly the limits, although 0.7 - 0.4 is a little less than 0.3 as a float.
        ((reading(0, 100, 0.45), reading(180, 100, 0.75)), 180),
        ((reading(0, 100, 0.55), reading(180, 100, 0.85)), 180),
        ((reading(0, 100, 0.55001), reading(180, 100, 0.85)), None),
        ((reading(0, 100, 0.3), reading(180, 100, 0.75 - 1e-12)), 180),
        ((reading(0, 100, 0.3), reading(180, 100, 0.74999)), None),
        ((reading(0, 100, 0.9), reading(180, 100, 0.9)), None),
        # A reading that hit the output bound is no evidence, whichever direction it is.
        ((reading(0, 100, truncated=True),), None),
        ((reading(0, 95, 0.3), reading(180, truncated=True)), None),
        ((reading(0, 95, 0.95), reading(180, 100, 0.3, truncated=True)), None),
    ],
)
def test_only_a_clear_difference_decides(readings, decided):
    assert comparison.decide(readings, RULES) == decided


@pytest.mark.parametrize(
    "readings",
    [
        (),
        (reading(180), reading(0)),
        (reading(0),),  # enough text, but the other direction was not read
        (reading(0), reading(90)),
        (reading(0, 10, crosswise=90), reading(180)),
        (reading(0), reading(180), reading(270)),
        (reading(0, 3), reading(180)),
    ],
)
def test_readings_that_the_rule_does_not_ask_for_are_inconsistent(readings):
    with pytest.raises(ValueError):
        comparison.decide(readings, RULES)


def test_profiles_without_the_option_keep_their_digest():
    old = profile()
    assert "ocr_comparison" not in old.model_dump(mode="json")["geometry"]
    # Recorded with 0.2.0a4 for exactly this profile.
    assert profile_digest(old) == "82b0861ab4507d5a905ff9433012576a2c8261b1aa98628949ae49d10eb5d3cc"
    assert profile_digest(profile(ocr_comparison=RULES)) != profile_digest(old)


def test_the_option_needs_orientation_and_ocr():
    with pytest.raises(ValidationError):
        GeometryRules(orientation=False, ocr_comparison=RULES)
    with pytest.raises(ValidationError):
        RecognitionProfile(name="x", revision=1, geometry=GeometryRules(ocr_comparison=RULES))


@pytest.mark.parametrize(
    "limits",
    [
        {"min_characters": 0},
        {"min_confidence": 1.1},
        {"min_difference": 0},
        {"min_difference": float("nan")},
    ],
)
def test_limits_are_strict(limits):
    with pytest.raises(ValidationError):
        OrientationComparisonRules(**limits)


def test_a_reading_cannot_hold_more_text_than_one_ocr_pass():
    reading(0, MAX_PAGE_TEXT - 1, crosswise=1)
    with pytest.raises(ValidationError):
        reading(0, MAX_PAGE_TEXT, crosswise=1)


def test_only_orientation_observations_carry_a_comparison():
    evidence = OrientationComparison(
        readings=(reading(0, 95, 0.3), reading(180)), orientation_degrees=180
    )
    with pytest.raises(ValidationError):
        item("skew", orientation_comparison=evidence)
    assert "orientation_comparison" not in item("skew").model_dump(mode="json")


RASTER = RasterGeometry(
    media_box=(0, 0, 100, 200),
    crop_box=(0, 0, 100, 200),
    rotation_clockwise=0,
    dpi=100,
    width_px=139,
    height_px=278,
)


def item(kind, **fields):
    engine = Engine(name="tesseract", version="5", parameters={"osd": "a" * 64})
    return Observation(
        kind=kind,
        source_page_id="sha256:" + "b" * 64 + ":page:1",
        source_sha256="b" * 64,
        engine=engine,
        raster=RASTER,
        **fields,
    )


def line(turn, *, value="Rechnung", confidence=0.9, box=(10, 20, 90, 31)):
    """A line that OCR read in ``box`` after turning the page clockwise by ``turn``."""
    x0, y0, x1, y1 = box
    corners = ((x0, y0), (x1, y0), (x1, y1), (x0, y1))
    placed = (original_pixel(p, RASTER.width_px, RASTER.height_px, turn) for p in corners)
    location = quad_to_points(RASTER, tuple(placed))
    return item("ocr_text", value=value, confidence=confidence, location=location)


def evidence(*readings, decided=None):
    return OrientationComparison(readings=readings, orientation_degrees=decided)


UPSIDE_DOWN = evidence(reading(0, 38, 0.3), reading(180, 40, 0.9), decided=180)
UPRIGHT = evidence(reading(0, 40, 0.9), reading(180, 38, 0.3), decided=0)
UNDECIDED = evidence(reading(0, 40, 0.9), reading(180, 40, 0.85))


def page_items(
    found=UPSIDE_DOWN,
    *,
    applied=180,
    review=(),
    osd=(180, 3.0),
    selected=True,
    lines=None,
    source_review=(),
):
    """A page whose OCR text is 'Rechnung' five times, read after the applied turn."""
    if lines is None:
        lines = [line(applied)] * 5
    source = TextSource(
        page_class="scanned" if selected else "native",
        character_count=0 if selected else 5,
        image_coverage=1.0 if selected else 0.0,
        decision="ocr" if selected else "text_layer",
        status="complete" if selected else "not_required",
        orientation_applied=applied,
    )
    return [
        item(
            "orientation",
            orientation_degrees=osd[0],
            orientation_confidence=osd[1],
            orientation_comparison=found,
            review=review,
        ),
        item("text_source", text_source=source, review=source_review),
        *(lines if selected else ()),
    ]


COMPARED = profile(ocr_comparison=RULES)


CROSSWISE = {"value": "quer", "box": (100, 20, 110, 90)}
SIDEWAYS = evidence(
    reading(0, 0, crosswise=44),
    reading(90, 40, 0.9, crosswise=4),
    reading(270, 38, 0.3, crosswise=4),
    decided=90,
)


@pytest.mark.parametrize(
    "items",
    [
        page_items(),
        page_items(UPRIGHT, applied=0),
        page_items(UNDECIDED, applied=0, review=REVIEW),  # nothing is turned, the review stays
        page_items(SIDEWAYS, applied=90, lines=[line(90)] * 5 + [line(90, **CROSSWISE)]),
        page_items(
            evidence(reading(0, 40, truncated=True)),
            applied=0,
            review=REVIEW,
            source_review=(OVERFLOW,),
        ),
    ],
)
def test_consistent_comparison_evidence_is_accepted(items):
    check_geometry(items, COMPARED)


@pytest.mark.parametrize(
    "items, policy",
    [
        # The decision is not what the readings say.
        (page_items(evidence(*UPSIDE_DOWN.readings, decided=0), applied=0), COMPARED),
        (page_items(evidence(*UPSIDE_DOWN.readings), applied=0, review=REVIEW), COMPARED),
        (page_items(applied=0), COMPARED),  # decided, but not applied
        (page_items(review=REVIEW), COMPARED),  # decided, but still under review
        (page_items(osd=(180, 12.0)), COMPARED),  # a certain page needs no comparison
        (page_items(None, applied=0, review=REVIEW), COMPARED),  # comparison left out
        (page_items(), profile()),  # the profile does not ask for it
        (page_items(selected=False), COMPARED),  # OCR did not read this page
        (page_items(evidence(reading(180, 40, 0.9), decided=180)), COMPARED),
        (page_items(review=(comparison.STOPPED,)), COMPARED),  # stopped, yet evidence
        # The winning reading is not the page's own text, confidence, or line direction.
        (page_items(lines=[]), COMPARED),
        (page_items(lines=[line(180)] * 4), COMPARED),
        (page_items(lines=[line(180, confidence=0.1)] * 5), COMPARED),
        (page_items(lines=[line(180)] * 4 + [line(180, box=(10, 20, 21, 90))]), COMPARED),
        (page_items(lines=[line(0)] * 5), COMPARED),  # placed as if nothing was turned
        (
            page_items(
                SIDEWAYS,
                applied=90,
                lines=[line(90, confidence=0.1)] * 5 + [line(90, **CROSSWISE)],
            ),
            COMPARED,
        ),
        # The output bound was hit, but only one of the two places says so.
        (page_items(source_review=(OVERFLOW,)), COMPARED),
        (
            page_items(evidence(reading(0, 40, truncated=True)), applied=0, review=REVIEW),
            COMPARED,
        ),
    ],
)
def test_inconsistent_comparison_evidence_is_rejected(items, policy):
    with pytest.raises(IsolationError, match="WORKER_PROTOCOL"):
        check_geometry(items, policy)


@pytest.mark.parametrize(
    "changes",
    [
        {"location": None},
        {"location": line(180).location[:3]},
        {"location": line(180).location[1:] + line(180).location[:1]},  # another corner order
        {"location": tuple(line(180).location[i] for i in (0, 3, 2, 1))},  # mirrored
        {"location": tuple((x, y - 200) for x, y in line(180).location)},  # off the raster
        {"location": tuple((x + 0.2, y) for x, y in line(180).location)},  # between two pixels
        {"value": None},
        {"confidence": None},
        {"location": ((float("inf"), 1.0), *line(180).location[1:])},
        {"location": ((float("nan"), 1.0), *line(180).location[1:])},
        {"raster": None},
        {"raster": RASTER.model_copy(update={"width_px": 278})},
    ],
)
def test_a_line_without_its_place_on_the_compared_raster_is_rejected(changes):
    lines = [line(180)] * 4 + [line(180).model_copy(update=changes)]
    with pytest.raises(IsolationError, match="WORKER_PROTOCOL"):
        check_geometry(page_items(lines=lines), COMPARED)


def test_a_stopped_comparison_leaves_the_page_uncertain_and_is_not_cached():
    from iceshelf_capture.models_observation import ObservationSet

    items = page_items(None, applied=0, review=(*REVIEW, comparison.STOPPED))
    check_geometry(items, COMPARED)
    result = ObservationSet(
        operation="recognize", source_sha256="b" * 64, pages=(1,), observations=tuple(items)
    )
    assert not reusable(result)
    decided = result.model_copy(update={"observations": tuple(page_items())})
    assert reusable(decided)


@pytest.mark.parametrize(
    "kind, osd, turn, wrong_osd, wrong",
    [
        ("receipt", None, 180, False, False),
        ("receipt", 180, None, False, False),
        ("receipt", 0, 180, True, False),  # an OSD error the comparison corrects
        ("receipt", 180, 0, False, True),
        ("blank", None, 180, False, True),
        ("blank", None, None, False, False),
    ],
)
def test_the_evaluation_judges_osd_and_the_comparison_apart(kind, osd, turn, wrong_osd, wrong):
    assert judged(kind, 180, osd, turn) == {"wrong_osd": wrong_osd, "wrong": wrong}


def test_the_evaluation_fails_when_a_page_lost_its_comparison():
    row = {
        "kind": "receipt",
        "certain_osd_cw": None,
        "compared": True,
        "comparison_cw": 180,
        "wrong_osd": False,
        "wrong": False,
    }
    assert summarize([row, row | {"wrong_osd": True}])["ok"]
    assert not summarize([row, row | {"wrong": True}])["ok"]
    assert not summarize([row, row | {"compared": False, "comparison_cw": None}])["ok"]
    assert not summarize([])["ok"]


@pytest.mark.parametrize("crop", [(0, 0, 0, 200), (0, 0, 100, 0), (100, 0, 0, 200)])
def test_a_raster_without_a_visible_region_is_rejected(crop):
    raster = RASTER.model_copy(update={"crop_box": crop})
    items = [each.model_copy(update={"raster": raster}) for each in page_items()]
    with pytest.raises(IsolationError, match="WORKER_PROTOCOL"):
        check_geometry(items, COMPARED)


@pytest.mark.parametrize(
    "raster", [None, RASTER.model_copy(update={"dpi": 200}), RASTER.model_copy(update={"dpi": 50})]
)
def test_the_text_source_and_the_comparison_name_the_same_raster(raster):
    items = page_items()
    items[1] = items[1].model_copy(update={"raster": raster})
    with pytest.raises(IsolationError, match="WORKER_PROTOCOL"):
        check_geometry(items, COMPARED)


def proposal(tmp_path, base, items):
    policy = base.model_copy(
        update={
            "geometry": GeometryRules(skew=False, ocr_comparison=RULES),
            "ocr": OCRRules(languages=("deu",)),
        }
    )
    path = pdf(tmp_path, 1)
    obs = observations(path, policy, [()])
    binding = {
        "source_page_id": f"sha256:{obs.source_sha256}:page:1",
        "source_sha256": obs.source_sha256,
        "profile": obs.profile,
    }
    found = tuple(each.model_copy(update=binding) for each in items)
    obs = obs.model_copy(update={"observations": (*obs.observations, *found)})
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
