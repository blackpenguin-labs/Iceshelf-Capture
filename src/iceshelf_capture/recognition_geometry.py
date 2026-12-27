"""Parent-side geometry observation shape and policy checks, including cache adoption."""

import math

from iceshelf_capture import orientation_comparison
from iceshelf_capture.errors import CaptureError, IsolationError
from iceshelf_capture.models_observation import Observation
from iceshelf_capture.ocr_limits import OVERFLOW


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


def _check_comparison(item, items, rules, applied, incomplete):
    """The comparison is present exactly when it was due and describes this page's own text."""
    found = item.orientation_comparison
    stopped = orientation_comparison.STOPPED in item.review
    due = (
        rules.ocr_comparison is not None
        and not orientation_comparison.osd_known(item, rules)
        and not incomplete
        and any(o.kind == "text_source" and o.text_source.decision == "ocr" for o in items)
    )
    if (found is not None) != (due and not stopped) or (stopped and not due):
        raise IsolationError("WORKER_PROTOCOL")
    if found is None:
        return
    lines = [o for o in items if o.kind == "ocr_text"]
    truncated = any(OVERFLOW in o.review for o in items if o.kind == "text_source")
    if not orientation_comparison.matches_page(item, applied, lines, truncated=truncated):
        raise IsolationError("WORKER_PROTOCOL")


def check_stored_comparison(items, profile):
    """Check a page of a stored observation set again before its comparison is relied on."""
    if any(o.orientation_comparison is not None for o in items):
        try:
            check_geometry(items, profile)
        except IsolationError:
            raise CaptureError(
                "Orientation evidence contradicts its comparison, its page, or the profile."
            ) from None


def check_geometry(items, profile):
    rules = profile.geometry
    incomplete = any(
        o.kind == "text_source" and o.text_source.status == "incomplete" for o in items
    )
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
    correction, known = 0, True
    if orientations:
        item = orientations[0]
        try:
            turn = orientation_comparison.correction(item, rules)
        except ValueError:
            raise IsolationError("WORKER_PROTOCOL") from None
        known = turn is not None
        if known == bool(item.review) or not item.engine.parameters.get("osd"):
            raise IsolationError("WORKER_PROTOCOL")
        correction = turn if known else 0
        _check_comparison(item, items, rules, correction, incomplete)
    for item in skews:
        angle = item.skew_degrees
        if not known and angle is not None:
            raise IsolationError("WORKER_PROTOCOL")
        if angle is None or not math.isfinite(angle) or abs(angle) > rules.max_skew_degrees:
            if not item.review:
                raise IsolationError("WORKER_PROTOCOL")
    for source in (o for o in items if o.kind == "text_source"):
        if source.text_source.orientation_applied != correction:
            raise IsolationError("WORKER_PROTOCOL")
        if orientations:
            osd = orientations[0].engine
            if source.engine.version != osd.version or source.engine.parameters.get(
                "osd"
            ) != osd.parameters.get("osd"):
                raise IsolationError("WORKER_PROTOCOL")
