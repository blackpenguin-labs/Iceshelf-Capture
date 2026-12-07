"""Child-only deskew raster mapping: source foreground through the matrix (#12b verify).

The fresh post-apply verification compares renders of the source and derivative
pages. Every source foreground pixel is mapped through the recorded deskew matrix
into the derivative raster, and the derivative must show foreground there. The
bounds are the page's effective visible bounds (CropBox ∩ MediaBox, #19), the
region PDFium renders and clips to.
"""

from iceshelf_capture import deskew
from iceshelf_capture.deskew import CROP_TOLERANCE_PT
from iceshelf_capture.errors import output_invalid
from iceshelf_capture.geometry import pixel_to_point, point_to_pixel

_IDENTITY = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)


def _neighborhood_foreground(data, width, height, px, py, radius) -> bool:
    """Derivative foreground within ``radius`` pixels (Chebyshev)."""
    if not (0 <= px < width and 0 <= py < height):
        return False
    for yy in range(max(0, py - radius), min(height - 1, py + radius) + 1):
        row = data[yy * width : (yy + 1) * width]
        start, end = max(0, px - radius), min(width - 1, px + radius)
        found = row.find(255, start)
        if 0 <= found <= end:
            return True
    return False


def mapped_foreground_ok(
    source_mask, source_geometry, derivative_mask, derivative_geometry, matrix, bounds
) -> bool:
    """The derivative shows foreground wherever the matrix maps source foreground.

    Every source foreground pixel is mapped through the matrix into the derivative
    raster. A mapped position beyond the CROP_TOLERANCE_PT tolerance outside the
    CropBox fails outright (nothing may leave the page); of the positions at least
    CROP_TOLERANCE_PT inside the CropBox, at least MIN_MAPPED_SHARE must find derivative
    foreground within ``deskew.verify_neighborhood_px`` pixels. The neighborhood covers
    raster quantization and antialiasing (one pixel is 0.48 pt at the fixed 150 DPI) plus
    PDFium's placement error for a matrix-rotated image, which grows with the page size
    (#207): 8 px on an A4 page at small angles. A whitened or clipped note wider than about
    twice the radius leaves a local hole that a global ink-count share could not see; positions
    within the tolerance of the edge (inside or outside) are clipped by rendering on both
    sides and are therefore neither required nor counted. Requiring the sliver between the
    edge and the tolerance rejected a fitted page whose scan border touches the page edge
    (#136): PDFium renders a rotated image's last fraction of a pixel at the edge too faintly
    for the foreground threshold, although no ink is lost. Source pixels are mapped from
    their centers and the mapped position is truncated to the derivative pixel that
    contains it.
    """
    source_data = source_mask.tobytes()
    derivative_data = derivative_mask.tobytes()
    sw, sh = source_mask.size
    dw, dh = derivative_mask.size
    radius = deskew.verify_neighborhood_px(dw, dh, matrix)
    source_media = source_geometry.media_box
    derivative_media = derivative_geometry.media_box
    required = misses = 0
    for y in range(sh):
        row = source_data[y * sw : (y + 1) * sw]
        x = row.find(255)
        while x >= 0:
            # Sample the pixel centre. The ink fills the pixel area; the corner (x, y) lies
            # on the pixel boundary, so any small negative mapped displacement truncates
            # into the neighboring pixel, a mean bias of half a pixel (up to one) that
            # adds to the renderer's own offset for matrix-rotated image XObjects
            # (about +1.6 px at /Rotate 180) and exhausted the neighborhood there.
            point = pixel_to_point(source_geometry, x + 0.5, y + 0.5)
            user = (source_media[0] + point[0], source_media[3] - point[1])
            mapped = deskew.map_user_point(matrix, user)
            margin = deskew.margin_pt(_IDENTITY, bounds, mapped)
            if margin < -CROP_TOLERANCE_PT:
                return False
            if margin >= CROP_TOLERANCE_PT:
                required += 1
                target = point_to_pixel(
                    derivative_geometry,
                    mapped[0] - derivative_media[0],
                    derivative_media[3] - mapped[1],
                )
                if not _neighborhood_foreground(
                    derivative_data, dw, dh, int(target[0]), int(target[1]), radius
                ):
                    misses += 1
            x = row.find(255, x + 1)
    return required == 0 or misses <= (1 - deskew.MIN_MAPPED_SHARE) * required


def _check_foreground_inside_crop(mask, geometry, bounds) -> None:
    """Derivative foreground bounding box (user space) must stay inside the visible bounds.

    PDFium clips page rendering to the visible bounds (CropBox ∩ MediaBox), so this is
    a structural bound that fails only if foreground appears outside the region the
    raster displays; the mapped-foreground comparison above detects foreground lost to
    that clipping.
    """
    box = mask.getbbox()
    if box is None:
        return
    media = geometry.media_box
    for x, y in (
        (box[0], box[1]),
        (box[2], box[1]),
        (box[2], box[3]),
        (box[0], box[3]),
    ):
        point = pixel_to_point(geometry, x, y)
        user = (media[0] + point[0], media[3] - point[1])
        if deskew.margin_pt(_IDENTITY, bounds, user) < -CROP_TOLERANCE_PT:
            raise output_invalid("deskew_crop")
