"""Child-only displayed orientation/skew observations; no PDF transformations."""

import math

from PIL import Image

from iceshelf_capture.geometry import tells_pixels_apart
from iceshelf_capture.models_observation import Observation, SkewComparison
from iceshelf_capture.native_skew import profile_skew
from iceshelf_capture.ocr_limits import OVERFLOW
from iceshelf_capture.orientation_comparison import STOPPED, UNDECIDED, UNKNOWN, compare, measure
from iceshelf_capture.skew_comparison import ORIENTATION_UNKNOWN, OUTSIDE, decide


def turn_upright(image, degrees):
    """Lossless quarter turns, clockwise in displayed raster coordinates."""
    method = {
        90: Image.Transpose.ROTATE_270,
        180: Image.Transpose.ROTATE_180,
        270: Image.Transpose.ROTATE_90,
    }
    return image.transpose(method[degrees]) if degrees else image


def _skew(upright, geometry, layout, rules, known):
    """The fields of the skew observation; nothing is measured on a page of unknown direction."""
    if not known:
        return {"review": (ORIENTATION_UNKNOWN,)}
    angle = layout.skew(upright, geometry.dpi)
    if angle is not None:
        if not math.isfinite(angle) or abs(angle) > 45.0 + 1e-5:
            return {"review": (OUTSIDE,)}
        # c_float radians can overshoot the degree boundary by a few ulps.
        angle = max(-45.0, min(45.0, angle))
    profile, distinctness, rival = profile_skew(upright)
    found = SkewComparison(
        layout_degrees=angle, profile_degrees=profile, distinctness=distinctness, rival=rival
    )
    degrees, reason = decide(found, rules.max_skew_degrees)
    return {
        "skew_degrees": degrees,
        "skew_comparison": found,
        "review": (reason,) if reason else (),
    }


def observe(image, geometry, context, osd, layout, *, read=None, stopped=False):
    """Orientation and skew of a page.

    ``read(degrees)`` returns the OCR lines and reasons after a turn and lets OCR decide an
    uncertain orientation (#85); ``stopped`` records that the parent had to leave this out.
    """
    rules = context.profile.geometry
    observations, correction, known = [], 0, True

    def measured(turn):
        lines, reasons = read(turn)
        return measure(
            turn,
            ((line.text, line.box, line.confidence) for line in lines),
            truncated=OVERFLOW in reasons,
        )

    def item(kind, engine, **fields):
        return Observation(
            kind=kind,
            source_page_id=context.page_id,
            source_sha256=context.source_sha256,
            profile=context.profile_ref,
            engine=engine.engine,
            raster=geometry,
            **fields,
        )

    if rules.orientation:
        detected, confidence = osd.orientation(image, geometry.dpi)
        known = detected is not None and confidence >= rules.min_orientation_confidence
        correction = detected if known else 0
        evidence, review = {}, () if known else (UNKNOWN,)
        comparable = not known and tells_pixels_apart(geometry)
        if comparable and stopped:
            review = (UNKNOWN, STOPPED)
        elif comparable and read is not None:
            found = compare(measured, rules.ocr_comparison)
            evidence = {"orientation_comparison": found}
            known = found.orientation_degrees is not None
            correction = found.orientation_degrees if known else 0
            review = () if known else (UNKNOWN, UNDECIDED)
        observations.append(
            item(
                "orientation",
                osd,
                orientation_degrees=detected,
                orientation_confidence=confidence,
                review=review,
                **evidence,
            )
        )
    upright = turn_upright(image, correction)
    if rules.skew:
        observations.append(item("skew", layout, **_skew(upright, geometry, layout, rules, known)))
    return observations, upright, correction
