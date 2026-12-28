"""Parent-side geometry observation shape and policy checks, including cache adoption."""

import math

from iceshelf_capture import orientation_comparison
from iceshelf_capture.errors import IsolationError
from iceshelf_capture.geometry import renderable, tells_pixels_apart, was_rendered
from iceshelf_capture.models_observation import Observation
from iceshelf_capture.ocr_limits import OVERFLOW
from iceshelf_capture.skew_comparison import ORIENTATION_UNKNOWN, OUTSIDE, decide


def incomplete_geometry(profile, digest, page, ref, engine, code):
    """Time/resource recovery records unknown geometry explicitly; never invent an angle."""
    rules = profile.geometry
    if not rules:
        return ()
    return tuple(
        Observation(
            kind=kind,
            source_page_id=f"sha256:{digest}:page:{page}",
            source_sha256=digest,
            profile=ref,
            engine=engine,
            review=(code,),
        )
        for kind, enabled in (("orientation", rules.orientation), ("skew", rules.skew))
        if enabled
    )


def _check_comparison(item, items, profile, applied, incomplete):
    """The comparison is present exactly when it was due and describes this page's own text."""
    rules, found = profile.geometry, item.orientation_comparison
    stopped = orientation_comparison.STOPPED in item.review
    uncertain = (
        rules.ocr_comparison is not None
        and not orientation_comparison.osd_known(item, rules)
        and not incomplete
        and any(o.kind == "text_source" and o.text_source.decision == "ocr" for o in items)
    )
    lines = [o for o in items if o.kind == "ocr_text"]
    if uncertain:
        source = next(o for o in items if o.kind == "text_source")
        if (
            any(other.raster != item.raster for other in (source, *lines))
            or item.raster.dpi != profile.dpi
            or not renderable(item.raster)
        ):
            raise IsolationError("WORKER_PROTOCOL")
    due = uncertain and tells_pixels_apart(item.raster)
    if (found is not None) != (due and not stopped) or (stopped and not due):
        raise IsolationError("WORKER_PROTOCOL")
    if found is None:
        return
    if not orientation_comparison.matches_page(
        item, applied, lines, truncated=OVERFLOW in source.review
    ):
        raise IsolationError("WORKER_PROTOCOL")


def _check_skew(item, rules, known, incomplete, stored):
    """The angle and the reason are exactly what the two measurements of the page decide.

    A stored set may come from a version without the measurements (before #88); a worker reply
    and a cache entry may not. A page that the limits stopped has no angle in any version.
    """
    found = item.skew_comparison
    if incomplete and (found is not None or item.skew_degrees is not None):
        raise IsolationError("WORKER_PROTOCOL")
    if found is not None:
        if not known or (item.skew_degrees, item.review) != _decided(found, rules):
            raise IsolationError("WORKER_PROTOCOL")
    elif not stored and (
        item.skew_degrees is not None
        or not (incomplete or item.review == ((OUTSIDE,) if known else (ORIENTATION_UNKNOWN,)))
    ):
        raise IsolationError("WORKER_PROTOCOL")


def _decided(found, rules):
    degrees, reason = decide(found, rules.max_skew_degrees)
    return degrees, (reason,) if reason else ()


def _incomplete(items):
    return any(o.kind == "text_source" and o.text_source.status == "incomplete" for o in items)


def check_stored_skew(items, profile):
    """Hold the skew of a stored page to its measurements, whatever else the profile asks for."""
    rules = profile.geometry
    skews = [o for o in items if o.kind == "skew"]
    incomplete = _incomplete(items)
    if not skews or not (incomplete or any(o.skew_comparison for o in skews)):
        return  # Without a skew, or from a version before #88.
    if rules is None or not rules.skew or len(skews) != 1:
        raise IsolationError("WORKER_PROTOCOL")
    known = not rules.orientation or any(
        orientation_comparison.correction(o, rules) is not None
        for o in items
        if o.kind == "orientation"
    )
    _check_skew(skews[0], rules, known, incomplete, True)


def _measured(item):
    """Whether a record states something that only a rendered page shows."""
    if item.kind == "text_source":
        return item.text_source.page_class is not None
    found = (
        item.orientation_degrees,
        item.orientation_confidence,
        item.skew_degrees,
        item.skew_comparison,
    )
    return item.kind == "ocr_text" or any(value is not None for value in found)


def _check_raster(rendered, stopped):
    """All records of a page name the raster that a version of this package rendered.

    The records of a page that the worker limits stopped name none and measure nothing.
    """
    raster = rendered[0].raster
    if any(
        o.raster != raster or (_measured(o) and (stopped or raster is None)) for o in rendered
    ) or (raster is not None and (stopped or not was_rendered(raster))):
        raise IsolationError("WORKER_PROTOCOL")


def check_page(items, rules):
    """The records of a page name one raster and one turn. Returns the turn, None if unknown.

    A page is rendered once, it is turned as its orientation proves, and the corners of its OCR
    lines show that turn. This holds for every version that stored recognition results, with or
    without a comparison.
    """
    rendered = [o for o in items if o.kind in ("orientation", "skew", "text_source", "ocr_text")]
    if rendered:
        _check_raster(rendered, _incomplete(items))
    orientations, skews, sources, lines = (
        [o for o in rendered if o.kind == kind]
        for kind in ("orientation", "skew", "text_source", "ocr_text")
    )
    if max(len(orientations), len(sources)) > 1 or (
        orientations and (rules is None or not rules.orientation)
    ):
        raise IsolationError("WORKER_PROTOCOL")
    turn = 0
    if orientations:
        try:
            turn = orientation_comparison.correction(orientations[0], rules)
        except ValueError:
            raise IsolationError("WORKER_PROTOCOL") from None
        # An unknown orientation says why, and a known one has nothing to say.
        if (turn is None) != bool(orientations[0].review):
            raise IsolationError("WORKER_PROTOCOL")
    if (
        (turn is None and any(o.skew_degrees is not None for o in skews))
        or any(o.text_source.orientation_applied != (turn or 0) for o in sources)
        or not all(orientation_comparison.reads_along(o, o.raster, turn or 0) for o in lines)
    ):
        raise IsolationError("WORKER_PROTOCOL")
    return turn


def check_geometry(items, profile, *, stored=False):
    rules = profile.geometry
    turn = check_page(items, rules)
    known = turn is not None
    incomplete = _incomplete(items)
    orientations = [o for o in items if o.kind == "orientation"]
    skews = [o for o in items if o.kind == "skew"]
    for values, enabled in (
        (orientations, rules is not None and rules.orientation),
        (skews, rules is not None and rules.skew),
    ):
        if len(values) != int(enabled):
            raise IsolationError("WORKER_PROTOCOL")
        for item in values:
            failed = incomplete and item.review in (("WORKER_TIMEOUT",), ("RESOURCE_LIMIT",))
            if (item.raster is None and not failed) or item.engine.name != "tesseract":
                raise IsolationError("WORKER_PROTOCOL")
    if orientations:
        item = orientations[0]
        if not item.engine.parameters.get("osd"):
            raise IsolationError("WORKER_PROTOCOL")
        _check_comparison(item, items, profile, turn or 0, incomplete)
    for item in skews:
        angle = item.skew_degrees
        if angle is None or not math.isfinite(angle) or abs(angle) > rules.max_skew_degrees:
            if not item.review:
                raise IsolationError("WORKER_PROTOCOL")
        _check_skew(item, rules, known, incomplete, stored)
    for source in (o for o in items if o.kind == "text_source"):
        if orientations:
            osd = orientations[0].engine
            if source.engine.version != osd.version or source.engine.parameters.get(
                "osd"
            ) != osd.parameters.get("osd"):
                raise IsolationError("WORKER_PROTOCOL")
