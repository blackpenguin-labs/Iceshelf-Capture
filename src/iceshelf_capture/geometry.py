"""Page coordinate contract for recognition (S1c.0): page points and rendered rasters.

Observation coordinates use the basis ``page-points/1``: PDF points (1/72 inch) in the page's
unrotated MediaBox space, origin at the MediaBox top-left corner, x to the right, y downward.
They do not change when a plan only changes /Rotate, so a located code or zone stays valid.

Rasters are rendered as displayed: the CropBox region, rotated clockwise by the page's
effective rotation, at a given DPI. ``RasterGeometry`` holds everything needed to convert
between raster pixels and page points exactly.
"""

import math
import struct
from typing import Literal

from pydantic import Field

from iceshelf_capture.limits import MAX_PAGE_PIXELS, MAX_SIDE_PX
from iceshelf_capture.models import Record

Box = tuple[float, float, float, float]  # PDF user space: x0, y0, x1, y1 (y upward)
Point = tuple[float, float]
MAX_SINGLE = (2 - 2**-23) * 2.0**127  # the largest finite IEEE 754 single-precision value


class RasterGeometry(Record):
    media_box: Box
    crop_box: Box
    rotation_clockwise: Literal[0, 90, 180, 270]
    dpi: float = Field(gt=0, le=1200)
    width_px: int = Field(gt=0)
    height_px: int = Field(gt=0)


def single(value: float) -> float:
    """``value`` rounded to IEEE 754 single precision (nearest, ties to even), as C ``float``.

    A value beyond the single-precision range becomes infinite, as in PDFium.
    """
    try:
        (rounded,) = struct.unpack("f", struct.pack("f", value))
    except OverflowError:  # Python 3.13 and later raise here, 3.12 packs the infinity.
        return math.copysign(math.inf, value)
    return rounded


def raster_side(low: float, high: float, scale: float) -> int:
    """Pixels of one displayed raster side that spans ``low`` to ``high`` in user space.

    The rule mirrors the bitmap pypdfium2 renders (#216), checked against pypdfium2 5.14.0
    and 5.15.2 with PDFium 156.0.8076 and 159.0.8149, whose code for it is identical:

    - PDFium's ``CPDF_Page::UpdateDimensions`` holds the page size as ``float``: each side is
      the single-precision difference ``right - left`` of the single-precision coordinates of
      the CropBox intersected with the MediaBox, swapped for /Rotate 90 and 270.
      ``FPDF_GetPageWidthF`` and ``FPDF_GetPageHeightF`` return it.
    - pypdfium2's ``PdfPage.render`` sizes the bitmap as ``ceil(page.get_width() * scale)``,
      a double product of that ``float`` with ``scale = dpi / 72``.

    The difference must be single precision too: a double difference of the same coordinates
    can scale to the other side of an integer, and the size was one pixel off. A Python double
    difference of two ``float`` values, rounded once to ``float``, is the correctly rounded
    single-precision difference (53 >= 2 * 24 + 2 bits). A side that starts at 0 is the same
    in both precisions.

    A side beyond single precision has no size at any ``scale`` and raises ``OverflowError``.
    """
    side = single(single(high) - single(low))
    if not math.isfinite(side):
        raise OverflowError("A page side exceeds single precision.")
    return math.ceil(side * scale)


def expected_size(crop_box: Box, rotation: int, dpi: float) -> tuple[int, int]:
    """Displayed raster size of the visible box at ``dpi``: the bitmap pypdfium2 renders."""
    scale = dpi / 72.0
    x0, y0, x1, y1 = crop_box
    width, height = raster_side(x0, x1, scale), raster_side(y0, y1, scale)
    return (height, width) if rotation in (90, 270) else (width, height)


def was_rendered(geometry: RasterGeometry) -> bool:
    """Whether a version of this package can have rendered this raster.

    Its boxes are finite, its visible region has a size in single precision, and it states that
    size. Versions before #216 rounded a side in another way and can be one pixel off, so this
    asks for less than ``renderable``.
    """
    if not all(abs(value) <= MAX_SINGLE for value in (*geometry.media_box, *geometry.crop_box)):
        return False
    try:
        size = expected_size(geometry.crop_box, geometry.rotation_clockwise, geometry.dpi)
    except OverflowError:
        return False
    stated = (geometry.width_px, geometry.height_px)
    return min(size) > 0 and all(abs(a - b) <= 1 for a, b in zip(stated, size, strict=True))


def renderable(geometry: RasterGeometry) -> bool:
    """Whether the renderer can produce this raster (``native_raster.page_geometry``).

    Its boxes hold finite single-precision coordinates. It has a visible region inside the
    MediaBox, the size that follows from the region, and no more pixels than the raster limits
    allow.
    """
    media, crop = geometry.media_box, geometry.crop_box
    width, height = geometry.width_px, geometry.height_px
    if (
        not all(abs(value) <= MAX_SINGLE and single(value) == value for value in (*media, *crop))
        or not (media[0] <= crop[0] < crop[2] <= media[2])
        or not (media[1] <= crop[1] < crop[3] <= media[3])
        or max(width, height) > MAX_SIDE_PX
        or width * height > MAX_PAGE_PIXELS
    ):
        return False
    try:
        return expected_size(crop, geometry.rotation_clockwise, geometry.dpi) == (width, height)
    except OverflowError:  # two valid coordinates whose distance is not one
        return False


def tells_pixels_apart(geometry: RasterGeometry) -> bool:
    """Whether ``page-points/1`` carries whole pixels of a rendered raster there and back.

    Page points count from the MediaBox. Far from it, or on a sliver of a page, one pixel can be
    less than the step between two numbers. Eight steps per pixel leave room for the rounding of
    both directions.
    """
    x0, y0, x1, y1 = (abs(value) for value in geometry.media_box)
    _, _, scale_u, scale_v = _unrotated(geometry)
    return 8 * math.ulp(max(x0, x1)) * scale_u <= 1 and 8 * math.ulp(max(y0, y1)) * scale_v <= 1


def _unrotated(geometry: RasterGeometry) -> tuple[float, float, float, float]:
    """Unrotated raster size and the effective per-axis scale (pixels per point).

    The renderer stretches the CropBox onto whole pixels, so the effective scale differs
    slightly from dpi/72 and per axis; conversions use it to stay exact.
    """
    cx0, cy0, cx1, cy1 = geometry.crop_box
    if geometry.rotation_clockwise in (90, 270):
        width0, height0 = geometry.height_px, geometry.width_px
    else:
        width0, height0 = geometry.width_px, geometry.height_px
    return width0, height0, width0 / (cx1 - cx0), height0 / (cy1 - cy0)


def pixel_to_point(geometry: RasterGeometry, x: float, y: float) -> Point:
    """Displayed-raster pixel coordinates to ``page-points/1``."""
    width0, height0, scale_u, scale_v = _unrotated(geometry)
    cx0, _, _, cy1 = geometry.crop_box
    rotation = geometry.rotation_clockwise
    # Undo the clockwise display rotation to get unrotated crop-raster coordinates (u, v).
    if rotation == 0:
        u, v = x, y
    elif rotation == 90:
        u, v = y, height0 - x
    elif rotation == 180:
        u, v = width0 - x, height0 - y
    else:
        u, v = width0 - y, x
    user_x = cx0 + u / scale_u
    user_y = cy1 - v / scale_v
    mx0, _, _, my1 = geometry.media_box
    return (user_x - mx0, my1 - user_y)


def point_to_pixel(geometry: RasterGeometry, x: float, y: float) -> Point:
    """``page-points/1`` to displayed-raster pixel coordinates (inverse of pixel_to_point)."""
    width0, height0, scale_u, scale_v = _unrotated(geometry)
    mx0, _, _, my1 = geometry.media_box
    user_x, user_y = x + mx0, my1 - y
    cx0, _, _, cy1 = geometry.crop_box
    u = (user_x - cx0) * scale_u
    v = (cy1 - user_y) * scale_v
    rotation = geometry.rotation_clockwise
    if rotation == 0:
        return (u, v)
    if rotation == 90:
        return (height0 - v, u)
    if rotation == 180:
        return (width0 - u, height0 - v)
    return (v, width0 - u)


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


def quad_to_points(geometry: RasterGeometry, quad: tuple[Point, ...]) -> tuple[Point, ...]:
    """Map a pixel polygon (e.g. a barcode position) to page points, keeping vertex order."""
    return tuple(pixel_to_point(geometry, px, py) for px, py in quad)
