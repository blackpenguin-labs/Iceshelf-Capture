"""Parent-side geometry observation shape and policy checks, including cache adoption."""

import math

from iceshelf_capture.errors import IsolationError
from iceshelf_capture.models_observation import Observation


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
        known = (
            item.orientation_degrees is not None
            and item.orientation_confidence is not None
            and item.orientation_confidence >= rules.min_orientation_confidence
        )
        if known == bool(item.review) or not item.engine.parameters.get("osd"):
            raise IsolationError("WORKER_PROTOCOL")
        correction = item.orientation_degrees if known else 0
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
