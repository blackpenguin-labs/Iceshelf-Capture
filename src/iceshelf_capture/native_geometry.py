"""Child-only displayed orientation/skew observations; no PDF transformations."""

import math

from PIL import Image

from iceshelf_capture.models_observation import Observation
from iceshelf_capture.orientation_comparison import STOPPED, UNDECIDED, UNKNOWN, compare


def turn_upright(image, degrees):
    """Lossless quarter turns, clockwise in displayed raster coordinates."""
    method = {
        90: Image.Transpose.ROTATE_270,
        180: Image.Transpose.ROTATE_180,
        270: Image.Transpose.ROTATE_90,
    }
    return image.transpose(method[degrees]) if degrees else image


def original_pixel(point, width, height, degrees):
    """Inverse clockwise turn for continuous pixel edges (not pixel-center indices)."""
    x, y = point
    if degrees == 90:
        return y, height - x
    if degrees == 180:
        return width - x, height - y
    if degrees == 270:
        return width - y, x
    return point


def observe(image, geometry, context, osd, layout, *, read=None, stopped=False):
    """Orientation and skew of a page.

    ``read(degrees)`` returns the OCR lines after a turn and lets OCR decide an uncertain
    orientation (#85); ``stopped`` records that the parent had to leave this out.
    """
    rules = context.profile.geometry
    observations, correction, known = [], 0, True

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
        if not known and stopped:
            review = (UNKNOWN, STOPPED)
        elif not known and read is not None:
            found = compare(
                lambda turn: ((o.text, o.box, o.confidence) for o in read(turn)[0]),
                rules.ocr_comparison,
            )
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
        angle = layout.skew(upright, geometry.dpi) if known else None
        reason = (
            "Orientation unknown; skew not measured"
            if not known
            else "No text lines for skew measurement"
            if angle is None
            else "Skew exceeds maximum degrees"
            if abs(angle) > rules.max_skew_degrees
            else None
        )
        if angle is not None:
            if not math.isfinite(angle) or abs(angle) > 45.0 + 1e-5:
                angle, reason = None, "Skew outside supported range [-45, 45]"
            else:
                # c_float radians can overshoot the degree boundary by a few ulps.
                angle = max(-45.0, min(45.0, angle))
                reason = (
                    "Skew exceeds maximum degrees" if abs(angle) > rules.max_skew_degrees else None
                )
        observations.append(
            item("skew", layout, skew_degrees=angle, review=(reason,) if reason else ())
        )
    return observations, upright, correction
