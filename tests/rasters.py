"""The raster that hand-written observations of a rendered page name."""

from iceshelf_capture.geometry import RasterGeometry

LETTER = RasterGeometry(
    media_box=(0.0, 0.0, 612.0, 792.0),
    crop_box=(0.0, 0.0, 612.0, 792.0),
    rotation_clockwise=0,
    dpi=72.0,
    width_px=612,
    height_px=792,
)
