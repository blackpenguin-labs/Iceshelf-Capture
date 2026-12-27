"""Decide an uncertain page orientation from OCR readings in several directions (#85).

Pure and free of native imports: the child measures and decides with these functions, and the
parent, the cache check, and the proposals derive the same decision again from the stored
evidence. Tesseract reads a text that stands upright with a much higher confidence than the
same text upside down. It also reads lines that run crosswise, by turning them itself, so the
confidence alone cannot separate 0 from 90 degrees; the shape of the line boxes does.
"""

import math

from iceshelf_capture.models_observation import (
    Observation,
    OrientationComparison,
    OrientationReading,
)
from iceshelf_capture.models_recognition import GeometryRules, OrientationComparisonRules

UNKNOWN = "Orientation unknown or below minimum OSD confidence"
UNDECIDED = "OCR comparison gives no clear direction"
STOPPED = "OCR comparison stopped at the worker limits"


def text_amount(text: str) -> int:
    """Letters and digits; punctuation and ruling marks are no evidence of a direction."""
    return sum(character.isalnum() for character in text)


def _mean(measured) -> float | None:
    total = sum(amount for amount, _ in measured)
    if not total:
        return None
    return sum(amount * confidence for amount, confidence in measured) / total


def measure(degrees, lines) -> OrientationReading:
    """Summarize ``(text, pixel box, confidence)`` lines read after a turn by ``degrees``."""
    upright, crosswise = [], 0
    for text, (x0, y0, x1, y1), confidence in lines:
        amount = text_amount(text)
        if y1 - y0 > x1 - x0:
            crosswise += amount
        else:
            upright.append((amount, confidence))
    return OrientationReading(
        degrees=degrees,
        characters=sum(amount for amount, _ in upright),
        crosswise_characters=crosswise,
        confidence=_mean(upright),
    )


def turns_to_read(first: OrientationReading, rules: OrientationComparisonRules) -> tuple[int, ...]:
    """The displayed page is read first and names the axis whose two directions compete."""
    if first.characters + first.crosswise_characters < rules.min_characters:
        return (0,)
    return (0, 90, 270) if first.crosswise_characters > first.characters else (0, 180)


def decide(
    readings: tuple[OrientationReading, ...], rules: OrientationComparisonRules
) -> int | None:
    """The clockwise correction, or None without a clear winner (rule ``ocr-comparison/1``)."""
    turns = tuple(item.degrees for item in readings)
    if not readings or turns[0] != 0 or turns != turns_to_read(readings[0], rules):
        raise ValueError("The readings do not follow the comparison rule.")
    if len(readings) == 1:
        return None
    other, best = sorted(readings[-2:], key=lambda item: item.confidence or 0.0)
    if (
        best.characters < rules.min_characters
        # Only a page with a clear main writing direction, and only like with like.
        or best.crosswise_characters * 2 > best.characters
        or other.characters * 2 < best.characters
        or best.confidence is None
        or other.confidence is None
        or best.confidence < rules.min_confidence
        or best.confidence - other.confidence < rules.min_difference
    ):
        return None
    return best.degrees


def compare(read, rules: OrientationComparisonRules) -> OrientationComparison:
    """Read the page in the directions the rule asks for; ``read(degrees)`` returns its lines."""
    first = measure(0, read(0))
    readings = (
        first,
        *(measure(degrees, read(degrees)) for degrees in turns_to_read(first, rules)[1:]),
    )
    return OrientationComparison(readings=readings, orientation_degrees=decide(readings, rules))


def osd_known(item: Observation, rules: GeometryRules) -> bool:
    return (
        item.orientation_degrees is not None
        and item.orientation_confidence is not None
        and item.orientation_confidence >= rules.min_orientation_confidence
    )


def correction(item: Observation, rules: GeometryRules) -> int | None:
    """The correction an orientation observation proves under the profile, or None.

    Raises ValueError when its comparison was not due or does not support its decision.
    """
    found = item.orientation_comparison
    if osd_known(item, rules):
        if found is not None:
            raise ValueError("A certain orientation has no comparison.")
        return item.orientation_degrees
    if found is None:
        return None
    if rules.ocr_comparison is None or found.orientation_degrees != decide(
        found.readings, rules.ocr_comparison
    ):
        raise ValueError("The comparison does not support its decision.")
    return found.orientation_degrees


def matches_page(found: OrientationComparison, applied: int, lines) -> bool:
    """Whether the reading of the applied turn is the page's own OCR text and confidence."""
    used = next((item for item in found.readings if item.degrees == applied), None)
    if used is None:
        return False
    measured = [(text_amount(line.value or ""), line.confidence or 0.0) for line in lines]
    if sum(amount for amount, _ in measured) != used.characters + used.crosswise_characters:
        return False
    # Page lines do not say which of them ran crosswise.
    mean = _mean(measured)
    return bool(
        used.crosswise_characters
        or mean is used.confidence
        or (
            mean is not None
            and used.confidence is not None
            and math.isclose(mean, used.confidence, abs_tol=1e-9)
        )
    )
