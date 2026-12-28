"""The decision between two measurements of the page skew (#88), without native code."""

import pytest
from pydantic import ValidationError

from iceshelf_capture.models_observation import SkewComparison
from iceshelf_capture.skew_comparison import (
    EXCEEDS,
    EXCEEDS_PROFILE,
    NO_LINES,
    UNCONFIRMED,
    decide,
)


def measured(layout, profile, distinctness=50.0, rival=0.0):
    return SkewComparison(
        layout_degrees=layout, profile_degrees=profile, distinctness=distinctness, rival=rival
    )


@pytest.mark.parametrize(
    ("comparison", "expected"),
    [
        # Both agree: the layout angle, exactly as before the comparison existed.
        (measured(2.04, 2.0), (2.04, None)),
        (measured(-1.3, -1.0, distinctness=1.2, rival=0.9), (-1.3, None)),
        (measured(0.0, 0.0, distinctness=3.0), (0.0, None)),
        (measured(0.0, -0.3), (0.0, None)),
        # The layout analysis answers 0.0 or nothing on a turned page: the profile measures it.
        (measured(0.0, 4.0), (4.0, None)),
        (measured(None, -4.0), (-4.0, None)),
        (measured(1.4, 1.0), (1.0, None)),
        (measured(None, 0.0), (0.0, None)),
        # A weak or a divided profile proves nothing, a level page included.
        (measured(0.0, 4.0, distinctness=4.9), (None, UNCONFIRMED)),
        # Tesseract saw about the same turn: a less distinct profile corrects it.
        (measured(-3.3, -4.0, distinctness=3.0), (-4.0, None)),
        (measured(-3.3, -4.0, distinctness=2.9), (None, UNCONFIRMED)),
        (measured(-2.9, -4.0, distinctness=4.9), (None, UNCONFIRMED)),
        # An exact 0.0 is no such support, however small the turn is.
        (measured(0.0, 0.8, distinctness=4.9), (None, UNCONFIRMED)),
        (measured(0.0, 0.0, distinctness=2.9), (None, UNCONFIRMED)),
        (measured(0.0, 0.0, rival=0.25), (None, UNCONFIRMED)),
        (measured(0.0, 8.0, rival=0.6), (None, UNCONFIRMED)),
        (measured(1.5, 3.0, distinctness=2.0), (None, UNCONFIRMED)),
        (measured(None, 3.0, distinctness=2.0), (None, NO_LINES)),
        # At the end of the searched range the true angle may lie beyond it.
        (measured(None, 12.0), (None, NO_LINES)),
        (measured(0.0, -12.0), (None, UNCONFIRMED)),
        # Beyond the profile maximum: reviewed as before, but one measurement alone never blocks.
        (measured(6.0, 6.1), (6.0, EXCEEDS)),
        (measured(-7.0, 1.0, distinctness=2.0), (-7.0, EXCEEDS)),
        # A clear profile below the maximum does not lift this block, nor turn it into a notice.
        (measured(5.2, 4.8), (5.2, EXCEEDS)),
        (measured(5.2, 5.6), (5.2, EXCEEDS)),
        (measured(-7.0, 1.0), (-7.0, EXCEEDS)),
        (measured(None, 7.0), (None, EXCEEDS_PROFILE)),
        (measured(0.0, -7.0), (None, EXCEEDS_PROFILE)),
    ],
)
def test_the_two_measurements_decide_the_skew(comparison, expected):
    assert decide(comparison, 5.0) == expected


def test_the_profile_maximum_moves_the_limit():
    assert decide(measured(None, 7.0), 10.0) == (7.0, None)
    # Beyond the range of the profile only the layout analysis measures.
    assert decide(measured(20.0, 0.0, distinctness=1.5), 45.0) == (20.0, None)
    assert decide(measured(13.0, 0.0), 15.0) == (13.0, None)
    assert decide(measured(16.0, 0.0), 15.0) == (16.0, EXCEEDS)


@pytest.mark.parametrize(
    "change",
    [
        {"profile_degrees": 12.1},
        {"layout_degrees": 45.1},
        {"distinctness": -1},
        {"distinctness": float("inf")},
        {"rival": 1.1},
        {"rival": float("nan")},
        {"rule": "skew-comparison/2"},
    ],
)
def test_impossible_measurements_are_refused(change):
    values = measured(1.0, 1.0).model_dump() | change
    with pytest.raises(ValidationError):
        SkewComparison.model_validate(values)
