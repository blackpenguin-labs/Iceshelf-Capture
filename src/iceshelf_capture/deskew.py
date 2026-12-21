"""Deskew contract (#12b): signed angles, user-space matrices, and the exact P/S wrappers.

``deskew_degrees`` is the clockwise correction as the page is displayed: positive values
rotate the displayed content clockwise. The wrapper matrix lives in unrotated user space
and is a counterclockwise (y-up) rotation about the center of the page's CropBox. Because
the ``/Rotate`` display rotation and the deskew rotation share the CropBox center, they
commute: the same user-space matrix produces the same visual correction for all four
``/Rotate`` values (proven by the rotation tests, not assumed).

Deskewed pages keep their original streams byte-identical: apply wraps them as
``[P, original streams..., S]`` with ``P = "q a b c d e f cm\\n"`` and ``S = "Q\\n"``, both
deterministic byte sequences whose SHA-256 the manifest records per occurrence.
"""

import math
from collections.abc import Sequence

# layout/2 suffix bounds: signed, 0 < |DEG| <= 10, at most two decimals.
MAX_LAYOUT_DEGREES = 10.0
MIN_LAYOUT_DEGREES = 0.01
# Proposal bounds (#12b): the smallest angle worth correcting, and the layout cap until
# #12a's recognition-profile geometry section supplies max_skew_degrees.
MIN_PROPOSAL_DEGREES = 0.3
MAX_PROPOSAL_DEGREES = 10.0
# Fit (#71): a page whose rotated foreground would leave the CropBox is rotated and
# uniformly scaled about the CropBox center, down to the caller's floor.
# The scale is quantized to SCALE_DECIMALS and rounded down, so the written matrix fits.
DEFAULT_MIN_FIT_SCALE = 0.95
HARD_MIN_FIT_SCALE = 0.90
SCALE_DECIMALS = 4
# Truncation check and ink verification render at these fixed DPIs; a pixel is 0.48 pt.
CHECK_DPI = 150.0
VERIFY_DPI = 150.0
# Documented tolerance for ink that would leave the CropBox (covers raster quantization).
CROP_TOLERANCE_PT = 2.0
# Fresh verification maps every source foreground pixel through the matrix: positions
# inside the CropBox must find derivative foreground within a Chebyshev pixel radius
# (one pixel is 0.48 pt at the fixed 150 DPI), and at least MIN_MAPPED_SHARE of them must.
# The radius is VERIFY_NEIGHBORHOOD_PX for raster quantization and antialiasing plus the
# bound of PDFium's image placement error (verify_neighborhood_px, #207).
VERIFY_NEIGHBORHOOD_PX = 2
MIN_MAPPED_SHARE = 0.99
# PDFium samples a rotated image through a device-to-image matrix whose coefficients it
# rounds to multiples of this step (CFX_BilinearMatrix in cfx_imagetransformer.cpp).
RENDER_MATRIX_STEP = 1 / 256
# Foreground test: the paper level is a high percentile of the rendered luminance, and a
# pixel is foreground when it is clearly darker than that level (a light-gray margin
# note) or clearly colored, meaning its channel spread max(R,G,B) - min(R,G,B) reaches
# MIN_COLOR_SPREAD (a colored stamp). Both light and colored marks near the page edge must
# count like dark ink, or the truncation check would let the deskew cut them.
PAPER_PERCENTILE = 95.0
PAPER_MARGIN_GRAY = 60.0
MIN_COLOR_SPREAD = 40
# A render whose estimated paper level is darker than this has no clear paper; the
# foreground test would be unreliable, so the deskew is rejected with a reason instead.
MIN_PAPER_LEVEL = 200
SUFFIX = b"Q\n"
MATRIX_DECIMALS = 6

Matrix = tuple[float, float, float, float, float, float]  # PDF cm: a b c d e f
CropBox = tuple[float, float, float, float]  # user space: x0, y0, x1, y1


def valid_layout_degrees(value: float) -> bool:
    """True for a nonzero angle within the layout/2 bounds, at two-decimal precision."""
    return (
        math.isfinite(value)
        and MIN_LAYOUT_DEGREES <= abs(value) <= MAX_LAYOUT_DEGREES
        and value == round(value, 2)
    )


def format_suffix_degrees(value: float) -> str:
    """Render an angle as the ``~DEG`` suffix text (always two decimals, sign only if negative)."""
    if not valid_layout_degrees(value):
        raise ValueError(f"Deskew angle {value!r} is outside the layout/2 bounds.")
    return f"{value:.2f}"


def valid_scale(value: float) -> bool:
    """True for a finite fit scale in the hard range at ``SCALE_DECIMALS`` precision."""
    return (
        type(value) in (float, int)
        and HARD_MIN_FIT_SCALE <= value <= 1.0
        and value == round(value, SCALE_DECIMALS)
    )


def deskew_matrix(degrees: float, crop_box: CropBox, scale: float = 1.0) -> Matrix:
    """Rotation times uniform scale about the CropBox center in unrotated user space.

    Positive ``degrees`` (clockwise as displayed) map to the counterclockwise (y-up)
    user-space rotation ``[[cos, sin], [-sin, cos]]``, multiplied by ``scale`` (1 = pure
    rotation, the plan/4 matrix byte for byte); ``e``/``f`` keep the center fixed.

    The coefficients are quantized to ``MATRIX_DECIMALS`` here, once: every consumer
    (the P wrapper, the truncation check, the manifest provenance, the fresh
    verification, and the text-layer quads) uses exactly the written coefficients, so
    the transform the PDF applies can never differ from the validated matrix, whatever
    the magnitude of the CropBox origin.
    """
    if not math.isfinite(degrees) or not math.isfinite(crop_box[0]):
        raise ValueError("Deskew geometry must be finite.")
    if not valid_scale(scale):
        raise ValueError("Deskew scale is outside the fit bounds.")
    x0, y0, x1, y1 = crop_box
    if not (math.isfinite(y1) and math.isfinite(x1)) or x1 <= x0 or y1 <= y0:
        raise ValueError("Deskew requires a nonempty CropBox.")
    angle = math.radians(degrees)
    cos, sin = scale * math.cos(angle), scale * math.sin(angle)
    center_x, center_y = (x0 + x1) / 2, (y0 + y1) / 2
    a, b, c, d = cos, -sin, sin, cos
    e = center_x - a * center_x - c * center_y
    f = center_y - b * center_x - d * center_y
    return tuple(round(value, MATRIX_DECIMALS) for value in (a, b, c, d, e, f))


def verify_neighborhood_px(width_px: int, height_px: int, matrix: Matrix) -> int:
    """Chebyshev radius in which the derivative render must show mapped foreground (#207).

    PDFium draws a matrix-rotated image by stretching it to device resolution and then
    sampling every device pixel of the result, which lies inside the page raster, through
    a device-to-image matrix rounded to multiples of RENDER_MATRIX_STEP. Each coefficient
    is off by up to half a step, so a pixel ``col + row`` pixels from the result's corner
    samples up to ``(col + row) / 512`` pixels away on each image axis, at most
    ``|cos| + |sin|`` times that on the page axes. Content drifts accordingly, growing
    across the page; vector content does not. VERIFY_NEIGHBORHOOD_PX on top covers
    quantization, antialiasing, and the sub-pixel sampling convention as before.
    """
    a, b = matrix[0], matrix[1]
    spread = (abs(a) + abs(b)) / math.hypot(a, b)
    drift = spread * (width_px + height_px) * RENDER_MATRIX_STEP / 2
    return VERIFY_NEIGHBORHOOD_PX + math.ceil(drift)


def prefix_stream(matrix: Matrix) -> bytes:
    """The deterministic P wrapper: ``q a b c d e f cm\\n`` with fixed decimal places."""
    if len(matrix) != 6 or not all(math.isfinite(value) for value in matrix):
        raise ValueError("Deskew matrix must be six finite numbers.")
    text = " ".join(f"{value:.{MATRIX_DECIMALS}f}" for value in matrix)
    return f"q {text} cm\n".encode("ascii")


def map_user_point(matrix: Matrix, point: tuple[float, float]) -> tuple[float, float]:
    """Apply the cm matrix to a user-space point."""
    a, b, c, d, e, f = matrix
    x, y = point
    return (a * x + c * y + e, b * x + d * y + f)


def map_page_polygon(matrix: Matrix, media_box, polygon) -> tuple[tuple[float, float], ...]:
    """Map a ``page-points/1`` polygon through the user-space deskew matrix.

    Page points are MediaBox-relative with a top-left origin; the conversion in and out
    of user space keeps the result in the same basis, so text-layer quads stay in
    ``page-points/1`` with their displayed reading direction rotated by the deskew.
    """
    mx0, _, _, my1 = media_box
    mapped = []
    for x, y in polygon:
        user = map_user_point(matrix, (mx0 + x, my1 - y))
        mapped.append((user[0] - mx0, my1 - user[1]))
    return tuple(mapped)


def margin_pt(matrix: Matrix, crop_box: CropBox, point: tuple[float, float]) -> float:
    """Signed distance of a transformed user-space point to the nearest CropBox edge.

    Positive values are inside the CropBox; negative values are outside it.
    """
    x, y = map_user_point(matrix, point)
    x0, y0, x1, y1 = crop_box
    return min(x - x0, x1 - x, y - y0, y1 - y)


def _scale_bound(degrees: float, crop_box: CropBox, points: Sequence[tuple[float, float]]) -> float:
    """Largest scale at which the unquantized transform keeps every point within tolerance.

    A point at offset ``u`` from the center (after the rotation) lands at ``center +
    scale * u``; each CropBox edge then bounds the scale linearly, so the bound is closed
    form. The caller verifies the result with the exact written matrix.
    """
    x0, y0, x1, y1 = crop_box
    center_x, center_y = (x0 + x1) / 2, (y0 + y1) / 2
    angle = math.radians(degrees)
    cos, sin = math.cos(angle), math.sin(angle)
    bound = math.inf
    for x, y in points:
        dx, dy = x - center_x, y - center_y
        ux, uy = cos * dx + sin * dy, -sin * dx + cos * dy
        for offset, half in ((ux, (x1 - x0) / 2), (uy, (y1 - y0) / 2)):
            if offset:
                bound = min(bound, (half + CROP_TOLERANCE_PT) / abs(offset))
    return bound


def fit_scale(
    degrees: float,
    crop_box: CropBox,
    points: Sequence[tuple[float, float]],
    min_fit_scale: float = DEFAULT_MIN_FIT_SCALE,
) -> tuple[float, float]:
    """The largest quantized scale in [min_fit_scale, 1] that fits, and its worst margin.

    ``points`` are the user-space foreground points the transformed page must keep within
    ``CROP_TOLERANCE_PT`` of the CropBox. The result is 1 when the pure rotation fits,
    otherwise the closed-form bound rounded down to ``SCALE_DECIMALS`` and re-checked with
    the exact written matrix (stepping down one quantum if its rounding made it miss).
    When even ``min_fit_scale`` does not fit, that scale is returned with its (too
    negative) margin, so the caller rejects the page with the measured overshoot. Margins
    are compared at three decimals, as Apply compares them, so a page Apply accepts as a
    pure rotation stays scale 1 (and plan/4) here.
    """

    if not valid_scale(min_fit_scale):
        raise ValueError("Invalid min_fit_scale.")

    def worst(scale: float) -> float:
        matrix = deskew_matrix(degrees, crop_box, scale)
        return round(min(margin_pt(matrix, crop_box, point) for point in points), 3)

    margin = worst(1.0)
    if margin >= -CROP_TOLERANCE_PT:
        return 1.0, margin
    quantum = 10**SCALE_DECIMALS
    step = math.floor(min(_scale_bound(degrees, crop_box, points), 1.0) * quantum)
    floor_step = round(min_fit_scale * quantum)
    while step >= floor_step:
        scale = step / quantum
        margin = worst(scale)
        if margin >= -CROP_TOLERANCE_PT:
            return scale, margin
        step -= 1
    return min_fit_scale, worst(min_fit_scale)


def rejection_reason(reason: str | None, degrees: float, scale: float, margin: float | None) -> str:
    """Human wording of a worker deskew rejection, shared by compose and Apply."""
    if reason == "annotations":
        return "the page has annotations or malformed /Annots and cannot be deskewed"
    if reason == "page_class":
        return "deskew applies only to scanned or hybrid pages"
    if reason == "unbalanced":
        return "the page's original content program is not balanced (q/Q)"
    if reason == "uncertain_paper":
        return "the page has no clear paper level, so the deskew cannot be checked for truncation"
    action = f"rotating by {degrees:g} degrees"
    if scale != 1.0:
        action += f" and scaling it to {scale:g}"
    return f"{action} would move ink {abs(margin or 0.0):.2f} pt outside the CropBox"
