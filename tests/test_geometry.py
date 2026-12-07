"""page-points/1 contract against real PDFium renders and the raster limits (S1c.0)."""

import io
import math

import pikepdf
import pytest

from iceshelf_capture.errors import CaptureError, IsolationError
from iceshelf_capture.geometry import (
    RasterGeometry,
    expected_size,
    pixel_to_point,
    point_to_pixel,
)
from iceshelf_capture.native_raster import (
    RasterBudget,
    open_document,
    render_page,
    resolve_boxes,
)

MEDIA = (0.0, 0.0, 400.0, 500.0)
CROP = (30.0, 40.0, 370.0, 480.0)


def marked_page(rotation, mark=(100.0, 150.0), crop=CROP, media=MEDIA):
    pdf = pikepdf.Pdf.new()
    page = pdf.add_blank_page(page_size=(media[2], media[3]))
    page.obj.MediaBox = pikepdf.Array(media)
    page.obj.CropBox = pikepdf.Array(crop)
    x, y = mark
    page.obj.Contents = pdf.make_stream(f"0 g {x - 5} {y - 5} 10 10 re f".encode())
    if rotation:
        page.rotate(rotation, relative=False)
    stream = io.BytesIO()
    pdf.save(stream)
    return stream.getvalue()


def opened(data):
    """The PDFium document and the resolved boxes of its first page."""
    return open_document(data), resolve_boxes(data, (1,))[1]


def centroid(image):
    width, height = image.size
    pixels = image.load()
    dark = [(x, y) for y in range(height) for x in range(width) if pixels[x, y] < 128]
    return (
        sum(x for x, _ in dark) / len(dark) + 0.5,
        sum(y for _, y in dark) / len(dark) + 0.5,
    )


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
@pytest.mark.parametrize("dpi", [72, 144, 300])
def test_point_pixel_mapping_matches_pdfium(rotation, dpi):
    document, document_boxes = opened(marked_page(rotation))
    image, geometry = render_page(document, 1, dpi, RasterBudget(), boxes=document_boxes)
    assert image.size == expected_size(CROP, rotation, dpi)
    # The mark's centre in page-points/1 (top-left MediaBox origin, y downward).
    expected = (100.0 - MEDIA[0], MEDIA[3] - 150.0)
    found = pixel_to_point(geometry, *centroid(image))
    assert found == pytest.approx(expected, abs=72 / dpi)
    back = pixel_to_point(geometry, *point_to_pixel(geometry, *expected))
    assert back == pytest.approx(expected, abs=1e-9)


def test_rotation_change_keeps_page_points():
    points = []
    for rotation in (0, 90):
        document, document_boxes = opened(marked_page(rotation))
        image, geometry = render_page(document, 1, 144, RasterBudget(), boxes=document_boxes)
        points.append(pixel_to_point(geometry, *centroid(image)))
    assert points[0] == pytest.approx(points[1], abs=0.5)


def test_raster_limits():
    document, document_boxes = opened(marked_page(0))
    with pytest.raises(CaptureError, match="DPI"):
        render_page(document, 1, 301, RasterBudget(), boxes=document_boxes)
    with pytest.raises(IsolationError, match="RESOURCE_LIMIT"):
        render_page(document, 1, 300, RasterBudget(remaining=100), boxes=document_boxes)
    huge, huge_boxes = opened(marked_page(0, crop=(0, 0, 14400, 14400), media=(0, 0, 14400, 14400)))
    with pytest.raises(IsolationError, match="RESOURCE_LIMIT"):
        render_page(huge, 1, 100, RasterBudget(), boxes=huge_boxes)
    with pytest.raises(CaptureError, match="does not exist"):
        render_page(document, 2, 72, RasterBudget(), boxes=document_boxes)


def test_geometry_model_is_strict():
    with pytest.raises(ValueError):
        RasterGeometry(
            media_box=MEDIA, crop_box=CROP, rotation_clockwise=45, dpi=72, width_px=1, height_px=1
        )


# A CropBox that extends beyond the MediaBox: PDFium renders and clips to the
# intersection of the two, not to the raw CropBox (#19).
OUTSIDE_CROP = (-30.0, -40.0, 430.0, 540.0)
PARTIAL_CROP = (30.0, 40.0, 430.0, 540.0)
DPI = 144


def test_render_uses_visible_crop_intersection():
    """The raster size matches what PDFium itself renders for the same page."""
    for crop in (CROP, OUTSIDE_CROP, PARTIAL_CROP):
        document, document_boxes = opened(marked_page(0, crop=crop))
        try:
            page = document[0]
            # Independent oracle: PDFium's own page bounding box and displayed size.
            visible = tuple(float(value) for value in page.get_bbox())
            expected = (
                math.ceil((visible[2] - visible[0]) * DPI / 72),
                math.ceil((visible[3] - visible[1]) * DPI / 72),
            )
            image = page.render(scale=DPI / 72).to_pil()
            raster, geometry = render_page(document, 1, DPI, RasterBudget(), boxes=document_boxes)
        finally:
            document.close()
        assert image.size == expected
        assert raster.size == expected
        assert geometry.crop_box == pytest.approx(visible)


@pytest.mark.parametrize("crop", [CROP, OUTSIDE_CROP, PARTIAL_CROP])
@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_visible_crop_point_mapping(rotation, crop):
    """The mark keeps its page point whatever the CropBox does to the raster."""
    document, document_boxes = opened(marked_page(rotation, crop=crop))
    try:
        image, geometry = render_page(document, 1, DPI, RasterBudget(), boxes=document_boxes)
    finally:
        document.close()
    # The mark's centre in page-points/1 (top-left MediaBox origin, y downward).
    expected = (100.0 - MEDIA[0], MEDIA[3] - 150.0)
    found = pixel_to_point(geometry, *centroid(image))
    assert found == pytest.approx(expected, abs=72 / DPI)
    back = pixel_to_point(geometry, *point_to_pixel(geometry, *expected))
    assert back == pytest.approx(expected, abs=1e-9)


def shifted_marked_page(mark, media, crop):
    """A marked page at a large integer origin (PDFium reports geometry in float32)."""
    pdf = pikepdf.Pdf.new()
    page = pdf.add_blank_page(page_size=(media[2] - media[0], media[3] - media[1]))
    page.obj.MediaBox = pikepdf.Array(media)
    page.obj.CropBox = pikepdf.Array(crop)
    x, y = mark
    page.obj.Contents = pdf.make_stream(f"0 g {x - 5} {y - 5} 10 10 re f".encode())
    stream = io.BytesIO()
    pdf.save(stream)
    return stream.getvalue()


@pytest.mark.parametrize(
    "crop",
    [(100030.0, 100040.0, 100370.0, 100460.0), (99970.0, 99960.0, 100430.0, 100540.0)],
    ids=["inside", "outside"],
)
def test_visible_crop_large_offset(crop):
    """CropBox beyond the MediaBox at a large integer origin maps like an inner crop."""
    media = (100000.0, 100000.0, 100400.0, 100500.0)
    mark = (100100.0, 100150.0)
    document, document_boxes = opened(shifted_marked_page(mark, media, crop))
    try:
        page = document[0]
        visible = tuple(float(value) for value in page.get_bbox())
        expected = (
            math.ceil((visible[2] - visible[0]) * DPI / 72),
            math.ceil((visible[3] - visible[1]) * DPI / 72),
        )
        image, geometry = render_page(document, 1, DPI, RasterBudget(), boxes=document_boxes)
    finally:
        document.close()
    assert image.size == expected
    found = pixel_to_point(geometry, *centroid(image))
    assert found == pytest.approx((mark[0] - media[0], media[3] - mark[1]), abs=72 / DPI)


@pytest.mark.parametrize(
    "crop",
    [(500.0, 500.0, 600.0, 600.0), (450.0, 0.0, 700.0, 500.0), (-100.0, 0.0, -10.0, 500.0)],
    ids=["enclosed", "right", "left"],
)
def test_disjoint_cropbox_is_rejected(crop):
    """A CropBox without visible MediaBox intersection is an explicit page error."""
    document, document_boxes = opened(marked_page(0, crop=crop))
    try:
        with pytest.raises(CaptureError, match="no visible intersection"):
            render_page(document, 1, DPI, RasterBudget(), boxes=document_boxes)
    finally:
        document.close()


def test_empty_cropbox_still_rejected():
    document, document_boxes = opened(marked_page(0, crop=(50.0, 50.0, 50.0, 50.0)))
    try:
        with pytest.raises(CaptureError, match="empty CropBox"):
            render_page(document, 1, DPI, RasterBudget(), boxes=document_boxes)
    finally:
        document.close()
