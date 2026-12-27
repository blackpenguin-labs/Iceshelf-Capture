"""Decide an uncertain page orientation from OCR readings in several directions (#85).

Pure and free of native imports: the child measures and decides with these functions, and the
parent, the cache check, and the proposals derive the same decision again from the stored
evidence. Tesseract reads a text that stands upright with a much higher confidence than the
same text upside down. It also reads lines that run crosswise, by turning them itself, so the
confidence alone cannot separate 0 from 90 degrees; the shape of the line boxes does.
"""

import math

from iceshelf_capture.geometry import original_pixel, point_to_pixel
from iceshelf_capture.models_observation import (
    Observation,
    OrientationComparison,
    OrientationReading,
)
from iceshelf_capture.models_recognition import GeometryRules, OrientationComparisonRules

UNKNOWN = "Orientation unknown or below minimum OSD confidence"
UNDECIDED = "OCR comparison gives no clear direction"
STOPPED = "OCR comparison stopped at the worker limits"


# Decimals of a confidence that count, so that 0.7 leads 0.4 by 0.3 although the binary
# difference is a little less.
PRECISION = 6


def text_amount(text: str) -> int:
    """Letters and digits; punctuation and ruling marks are no evidence of a direction."""
    return sum(character.isalnum() for character in text)


def _mean(measured) -> float | None:
    total = sum(amount for amount, _ in measured)
    if not total:
        return None
    return sum(amount * confidence for amount, confidence in measured) / total


def measure(degrees, lines, *, truncated=False) -> OrientationReading:
    """Summarize ``(text, pixel box, confidence)`` lines read after a turn by ``degrees``."""
    upright, crosswise = [], 0
    for text, (x0, y0, x1, y1), confidence in lines:
        amount = text_amount(text)
        if x0 == x1 or y0 == y1:
            continue  # a box without an area has no direction and is no evidence
        if y1 - y0 > x1 - x0:
            crosswise += amount
        else:
            upright.append((amount, confidence))
    return OrientationReading(
        degrees=degrees,
        characters=sum(amount for amount, _ in upright),
        crosswise_characters=crosswise,
        confidence=_mean(upright),
        truncated=truncated,
    )


def turns_to_read(first: OrientationReading, rules: OrientationComparisonRules) -> tuple[int, ...]:
    """The displayed page is read first and names the axis whose two directions compete."""
    if first.truncated or first.characters + first.crosswise_characters < rules.min_characters:
        return (0,)
    return (0, 90, 270) if first.crosswise_characters > first.characters else (0, 180)


def decide(
    readings: tuple[OrientationReading, ...], rules: OrientationComparisonRules
) -> int | None:
    """The clockwise correction, or None without a clear winner (rule ``ocr-comparison/1``)."""
    turns = tuple(item.degrees for item in readings)
    if not readings or turns[0] != 0 or turns != turns_to_read(readings[0], rules):
        raise ValueError("The readings do not follow the comparison rule.")
    if any(item.truncated for item in readings):
        return None  # The unread part of the page could change every measurement.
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
        or round(best.confidence, PRECISION) < rules.min_confidence
        or round(best.confidence - other.confidence, PRECISION) < rules.min_difference
    ):
        return None
    return best.degrees


def compare(read, rules: OrientationComparisonRules) -> OrientationComparison:
    """Read the page in the directions the rule asks for; ``read(degrees)`` measures one."""
    first = read(0)
    readings = (first, *(read(degrees) for degrees in turns_to_read(first, rules)[1:]))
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


def _pixel_box(line: Observation, raster, applied: int):
    """The box in which OCR read a page line on the turned raster, from its stored corners."""
    if line.raster != raster or len(line.location or ()) != 4:
        raise ValueError("A compared line needs its place on the compared raster.")
    if line.value is None or line.confidence is None:
        raise ValueError("A compared line needs its text and confidence.")
    width, height = raster.width_px, raster.height_px
    if applied in (90, 270):
        width, height = height, width
    corners = []
    for point in line.location:
        # The reverse turn of the upright raster leads from the displayed page back to it.
        turned = original_pixel(point_to_pixel(raster, *point), width, height, -applied % 360)
        corner = tuple(round(value) for value in turned)
        if any(abs(a - b) > 1e-3 for a, b in zip(turned, corner, strict=True)):
            raise ValueError("A compared line does not lie on whole pixels.")
        corners.append(corner)
    (x0, y0), (x1, y1) = corners[0], corners[2]
    if not (0 <= x0 <= x1 <= width and 0 <= y0 <= y1 <= height) or corners != [
        (x0, y0),
        (x1, y0),
        (x1, y1),
        (x0, y1),
    ]:
        raise ValueError("A compared line was not read in the applied direction.")
    return x0, y0, x1, y1


def matches_page(item: Observation, applied: int, lines, *, truncated: bool) -> bool:
    """Whether the reading of the applied turn is exactly what the page's OCR lines measure."""
    used = next(
        (each for each in item.orientation_comparison.readings if each.degrees == applied), None
    )
    if used is None:
        return False
    left, bottom, right, top = item.raster.crop_box
    if not (0 < right - left < math.inf and 0 < top - bottom < math.inf):
        return False  # The raster shows no region of the page.
    try:
        boxes = [
            (line.value, _pixel_box(line, item.raster, applied), line.confidence) for line in lines
        ]
        # Raises a ValueError too when the lines hold more text than one OCR pass returns.
        return measure(applied, boxes, truncated=truncated) == used
    except (ValueError, OverflowError):  # OverflowError: an infinite coordinate
        return False
