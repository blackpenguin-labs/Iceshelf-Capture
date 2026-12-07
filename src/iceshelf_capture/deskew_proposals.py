"""Deskew proposal rules (#12b): confident skew observations become layout/2 suffixes.

Proposals never execute anything: a ``skew`` observation becomes a ``~DEG`` page-reference
suffix only when the evidence is unambiguous and worth correcting. Uncertain detection
(observations with review reasons or without an angle) produces no suffix, never a silent
change; the observation's own review reasons stay visible in the observation set.

Bounds: ``MIN_DESKEW_DEGREES`` is the smallest angle worth correcting (documented default);
``MAX_DESKEW_DEGREES`` is the layout/2 cap. Once #12a's recognition-profile ``geometry``
section lands, its ``max_skew_degrees`` supersedes the cap; the rules stay here.

Observed angles are quantized deliberately to the layout/2 precision of two decimals
before any bound is applied, so a detector reporting higher precision can never crash
the CLI with a ValueError.

Uncertain or conflicting skew evidence on a raster page produces no suffix plus a
located, **blocking** review item (``uncertain_skew``): the operator decides the
correction, because uncertainty about a correction must not silently pass. Uncertain
means a measured angle with a review reason (#12a marks angles beyond
``max_skew_degrees`` this way), a usable angle next to angle-less evidence, or usable
angles that disagree. Angle-less evidence alone (no text lines, unknown orientation)
proposes no correction and yields an informational notice, like an unknown orientation;
excluded separator pages are not evaluated. Skew evidence on non-raster pages is
irrelevant and produces neither.
"""

from iceshelf_capture import deskew

MIN_DESKEW_DEGREES = 0.3
MAX_DESKEW_DEGREES = 10.0
# Multiple usable skew observations on one page must agree to this tolerance.
AGREEMENT_DEGREES = 0.2


def quantize_degrees(value: float) -> float:
    """Quantize an observed angle to the layout/2 precision of two decimals.

    Python's ``round`` halves to even on the binary double: 0.305 becomes 0.30 and
    2.345 becomes 2.35, because the stored doubles are just below/above the decimal
    midpoint. The quantized result is validated against the bounds below instead of
    raising, and zero is never proposed as a deskew.
    """
    return round(value, 2)


def _raster_page_class(observations) -> str | None:
    """Page class of the page's text_source observation, or None without one."""
    for observation in observations:
        if observation.kind != "text_source" or observation.text_source is None:
            continue
        if observation.review:
            return None
        return observation.text_source.page_class
    return None


def page_evidence(
    observations, *, minimum: float = MIN_DESKEW_DEGREES, maximum: float = MAX_DESKEW_DEGREES
) -> tuple[str, bool]:
    """The (suffix, uncertain) deskew evidence for one page's observations.

    ``skew_degrees`` follows the #12a convention: the clockwise correction to apply as
    the page is displayed, which is exactly the layout/2 suffix angle. ``uncertain`` is
    True exactly when the caller must emit a located review item: a reviewed measured
    angle, a usable angle next to angle-less evidence, or usable observations that
    disagree beyond AGREEMENT_DEGREES, all on a raster page.
    """
    page_class = _raster_page_class(observations)
    raster = page_class in ("scanned", "hybrid")
    skew_items = [observation for observation in observations if observation.kind == "skew"]
    usable = [
        quantize_degrees(observation.skew_degrees)
        for observation in skew_items
        if observation.skew_degrees is not None and not observation.review
    ]
    angle_less = any(observation.skew_degrees is None for observation in skew_items)
    # A measured angle that is reviewed (for example beyond max_skew_degrees), or a usable
    # angle next to angle-less evidence, is an uncertain correction. Angle-less evidence
    # alone (no text lines, unknown orientation) proposes nothing: see page_skew_notice.
    uncertain = raster and (
        any(o.review and o.skew_degrees is not None for o in skew_items)
        or (angle_less and bool(usable))
    )
    conflicting = raster and len(usable) > 1 and max(usable) - min(usable) > AGREEMENT_DEGREES
    if not raster or not usable or uncertain or conflicting:
        return "", uncertain or conflicting
    degrees = usable[0]
    if degrees == 0 or not minimum <= abs(degrees) <= min(maximum, deskew.MAX_LAYOUT_DEGREES):
        return "", False
    return "~" + deskew.format_suffix_degrees(degrees), False


def page_suffix(
    observations, *, minimum: float = MIN_DESKEW_DEGREES, maximum: float = MAX_DESKEW_DEGREES
) -> str:
    """The ``~DEG`` suffix for one page's observations, or "" when deskew is not proposed."""
    return page_evidence(observations, minimum=minimum, maximum=maximum)[0]


def page_skew_uncertain(observations, *, maximum: float = MAX_DESKEW_DEGREES) -> bool:
    """True when the page's skew evidence is uncertain or conflicting (review item)."""
    return page_evidence(observations, maximum=maximum)[1]


def page_skew_notice(observations) -> bool:
    """True when a raster page has only angle-less skew evidence (informational notice).

    Sparse pages (separator sheets, blank pages, short notes) routinely have no text
    lines to measure; like an unknown orientation, that proposes no correction and must
    not block the whole proposal.
    """
    raster = _raster_page_class(observations) in ("scanned", "hybrid")
    skew_items = [observation for observation in observations if observation.kind == "skew"]
    return (
        raster
        and bool(skew_items)
        and all(observation.skew_degrees is None for observation in skew_items)
    )
