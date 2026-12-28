"""Decide the skew of a page from two independent measurements (#88).

Pure and free of native imports: the child decides with ``decide``, and the parent derives the
same decision again from the stored measurements. Tesseract's layout analysis measures dense
text precisely, but it answers exactly 0.0, or finds no lines, when a page is turned too far or
holds too few lines. The projection profile (``native_skew``) measures those pages, but any
other straight pattern, such as a tilted stamp, can lead it. Neither is trusted alone unless the
profile is clear.
"""

from iceshelf_capture.models_observation import PROFILE_LIMIT, SkewComparison

ORIENTATION_UNKNOWN = "Orientation unknown; skew not measured"
OUTSIDE = "Skew outside supported range [-45, 45]"
NO_LINES = "No text lines for skew measurement"
UNCONFIRMED = "Skew not measured reliably"
EXCEEDS = "Skew exceeds maximum degrees"
EXCEEDS_PROFILE = "Skew exceeds maximum degrees in the row profile only"

# Two measurements agree within this many degrees. A layout angle that is only near still shows
# that the page is turned about that far, so a less distinct profile may correct it.
AGREEMENT, NEAR = 0.3, 1.0
# How far the best angle stands out: enough to support a level page, and enough to stand alone.
SUPPORTS, STANDS_ALONE = 3.0, 5.0
# Another direction with this share of the best one makes the page ambiguous.
RIVAL = 0.25


def decide(found: SkewComparison, maximum: float) -> tuple[float | None, str | None]:
    """The clockwise correction and the review reason (rule ``skew-comparison/1``)."""
    layout, profile = found.layout_degrees, found.profile_degrees
    # A layout angle beyond the maximum blocks, as it did before; no profile lifts that. Beyond
    # its own range the profile cannot judge a layout angle, so such an angle stands.
    if layout is not None and abs(layout) > min(maximum, PROFILE_LIMIT):
        return layout, EXCEEDS if abs(layout) > maximum else None
    agree = layout is not None and abs(layout - profile) <= AGREEMENT + 1e-9
    clear = abs(profile) < PROFILE_LIMIT and found.rival < RIVAL
    # An exact 0.0 is also what the layout analysis answers when it could not measure.
    if agree and (layout != 0 or (clear and found.distinctness >= SUPPORTS)):
        return layout, None
    near = bool(layout) and abs(layout - profile) <= NEAR
    if clear and found.distinctness >= (SUPPORTS if near else STANDS_ALONE):
        return (None, EXCEEDS_PROFILE) if abs(profile) > maximum else (profile, None)
    return None, NO_LINES if layout is None else UNCONFIRMED
