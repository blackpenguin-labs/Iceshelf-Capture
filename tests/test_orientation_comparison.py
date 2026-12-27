"""The pure rule that decides an uncertain orientation from OCR readings (#85)."""

import pytest
from pydantic import ValidationError

from iceshelf_capture import orientation_comparison as comparison
from iceshelf_capture.errors import IsolationError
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
from iceshelf_capture.proposals import propose
from iceshelf_capture.recognition_cache import reusable
from iceshelf_capture.recognition_geometry import check_geometry
from tests.test_proposals import observations, pdf
from tests.test_proposals import profile as _separator_profile

separator_profile = _separator_profile
RULES = OrientationComparisonRules(min_characters=20, min_confidence=0.75, min_difference=0.3)
REVIEW = ("Orientation unknown or below minimum OSD confidence",)


def reading(degrees, characters=100, confidence=0.9, crosswise=0):
    return OrientationReading(
        degrees=degrees,
        characters=characters,
        crosswise_characters=crosswise,
        confidence=confidence if characters else None,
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


def test_only_orientation_observations_carry_a_comparison():
    evidence = OrientationComparison(
        readings=(reading(0, 95, 0.3), reading(180)), orientation_degrees=180
    )
    with pytest.raises(ValidationError):
        item("skew", orientation_comparison=evidence)
    assert "orientation_comparison" not in item("skew").model_dump(mode="json")


def item(kind, **fields):
    engine = Engine(name="tesseract", version="5", parameters={"osd": "a" * 64})
    return Observation(
        kind=kind,
        source_page_id="sha256:" + "b" * 64 + ":page:1",
        source_sha256="b" * 64,
        engine=engine,
        raster={
            "media_box": (0, 0, 100, 100),
            "crop_box": (0, 0, 100, 100),
            "rotation_clockwise": 0,
            "dpi": 72,
            "width_px": 100,
            "height_px": 100,
        },
        **fields,
    )


def page_items(*, decided=180, applied=180, review=(), osd=(180, 3.0), selected=True, **changes):
    """A page whose OCR text is 'Rechnung' five times, read after the applied turn."""
    evidence = changes.get(
        "evidence",
        OrientationComparison(
            readings=(reading(0, 38, 0.3), reading(180, 40, 0.9)), orientation_degrees=decided
        ),
    )
    lines = [
        item(
            "ocr_text",
            value="Rechnung",
            confidence=0.9,
            location=((0.0, 0.0), (9.0, 0.0), (9.0, 1.0), (0.0, 1.0)),
        )
        for _ in range(5 if selected else 0)
    ]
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
            orientation_comparison=evidence,
            review=review,
        ),
        item("text_source", text_source=source),
        *lines,
    ]


COMPARED = profile(ocr_comparison=RULES)


def test_consistent_comparison_evidence_is_accepted():
    check_geometry(page_items(), COMPARED)
    # Undecided: nothing is turned and the review stays.
    undecided = OrientationComparison(readings=(reading(0, 40, 0.85), reading(180, 40, 0.9)))
    items = page_items(evidence=undecided, applied=0, review=REVIEW)
    items[2:] = [line.model_copy(update={"confidence": 0.85}) for line in items[2:]]
    check_geometry(items, COMPARED)


@pytest.mark.parametrize(
    "changes, policy",
    [
        ({"decided": 0, "applied": 0}, COMPARED),  # not what the readings say
        ({"decided": None, "applied": 0, "review": REVIEW}, COMPARED),
        ({"applied": 0}, COMPARED),  # decided, but not applied
        ({"review": REVIEW}, COMPARED),  # decided, but still under review
        ({"osd": (180, 12.0)}, COMPARED),  # a certain page needs no comparison
        ({"evidence": None, "applied": 0, "review": REVIEW}, COMPARED),  # comparison left out
        ({}, profile()),  # the profile does not ask for it
        ({"selected": False}, COMPARED),  # OCR did not read this page
        (
            {
                "evidence": OrientationComparison(
                    readings=(reading(0, 38, 0.3), reading(180, 99, 0.9)), orientation_degrees=180
                )
            },
            COMPARED,
        ),  # more text than the page has
        (
            {
                "evidence": OrientationComparison(
                    readings=(reading(0, 38, 0.3), reading(180, 40, 0.99)), orientation_degrees=180
                )
            },
            COMPARED,
        ),  # another confidence than the page's lines
        (
            {
                "evidence": OrientationComparison(
                    readings=(reading(180, 40, 0.9),), orientation_degrees=180
                )
            },
            COMPARED,
        ),
        ({"review": (comparison.STOPPED,)}, COMPARED),  # stopped, yet evidence
    ],
)
def test_inconsistent_comparison_evidence_is_rejected(changes, policy):
    with pytest.raises(IsolationError, match="WORKER_PROTOCOL"):
        check_geometry(page_items(**changes), policy)


def test_a_stopped_comparison_leaves_the_page_uncertain_and_is_not_cached():
    from iceshelf_capture.models_observation import ObservationSet

    items = page_items(evidence=None, applied=0, review=(*REVIEW, comparison.STOPPED))
    check_geometry(items, COMPARED)
    result = ObservationSet(
        operation="recognize", source_sha256="b" * 64, pages=(1,), observations=tuple(items)
    )
    assert not reusable(result)
    decided = result.model_copy(update={"observations": tuple(page_items())})
    assert reusable(decided)


def proposal(tmp_path, base, *, osd, evidence, review=()):
    policy = base.model_copy(
        update={
            "geometry": GeometryRules(ocr_comparison=RULES),
            "ocr": OCRRules(languages=("deu",)),
        }
    )
    path = pdf(tmp_path, 1)
    obs = observations(path, policy, [()])
    found = Observation(
        kind="orientation",
        source_page_id=f"sha256:{obs.source_sha256}:page:1",
        source_sha256=obs.source_sha256,
        profile=obs.profile,
        engine=Engine(name="tesseract", version="5"),
        orientation_degrees=osd[0],
        orientation_confidence=osd[1],
        orientation_comparison=evidence,
        review=review,
    )
    obs = obs.model_copy(update={"observations": (*obs.observations, found)})
    return propose([path], [obs], policy)


def rotations(result):
    return [action for action in result.actions if action.operation == "rotate"]


@pytest.mark.parametrize("osd", [(180, 3.0), (0, 2.0), (90, 1.0)])
def test_a_decided_turn_becomes_a_rotation_with_its_evidence(tmp_path, separator_profile, osd):
    evidence = OrientationComparison(
        readings=(reading(0, 95, 0.3), reading(180)), orientation_degrees=180
    )
    result = proposal(tmp_path, separator_profile, osd=osd, evidence=evidence)
    assert result.layout.outputs[0].pages == ("1:1@180",)
    (action,) = rotations(result)
    assert action.evidence[0].orientation_comparison == evidence
    assert "OCR comparison" in action.reason
    assert not result.review and not result.notices


def test_a_decided_upright_page_needs_no_review(tmp_path, separator_profile):
    evidence = OrientationComparison(
        readings=(reading(0), reading(180, 95, 0.3)), orientation_degrees=0
    )
    result = proposal(tmp_path, separator_profile, osd=(180, 3.0), evidence=evidence)
    assert result.layout.outputs[0].pages == ("1:1",)
    assert not rotations(result) and not result.review and not result.notices


def test_an_undecided_page_still_blocks(tmp_path, separator_profile):
    evidence = OrientationComparison(readings=(reading(0, 100, 0.85), reading(180, 100, 0.9)))
    result = proposal(tmp_path, separator_profile, osd=(180, 3.0), evidence=evidence, review=REVIEW)
    assert result.layout is None and not rotations(result)
    assert result.review[0].reason == "uncertain_orientation"


def test_a_proposal_does_not_trust_a_decision_that_the_readings_contradict(
    tmp_path, separator_profile
):
    from iceshelf_capture.errors import CaptureError

    wrong = OrientationComparison(
        readings=(reading(0), reading(180, 95, 0.3)), orientation_degrees=180
    )
    right = OrientationComparison(
        readings=(reading(0, 95, 0.3), reading(180)), orientation_degrees=180
    )
    # A decision against its readings, and a comparison although OSD was certain.
    for osd, evidence in (((180, 3.0), wrong), ((180, 20.0), right)):
        with pytest.raises(CaptureError, match="[Oo]rientation evidence"):
            proposal(tmp_path, separator_profile, osd=osd, evidence=evidence)


def test_a_decided_turn_under_review_still_blocks(tmp_path, separator_profile):
    evidence = OrientationComparison(
        readings=(reading(0, 95, 0.3), reading(180)), orientation_degrees=180
    )
    result = proposal(tmp_path, separator_profile, osd=(180, 3.0), evidence=evidence, review=REVIEW)
    assert result.layout is None and not rotations(result)
