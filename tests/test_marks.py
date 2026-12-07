"""The bounded mark search (#9): full-extent blob checks and explicit work bounds."""

import io
import json

import pikepdf
import pypdfium2 as pdfium
import pytest
from PIL import Image, ImageDraw

from corpus.scansim import Distortion, simulate
from corpus.testpack import PAGE_H, PAGE_W
from iceshelf_capture.geometry import RasterGeometry, expected_size, point_to_pixel
from iceshelf_capture.models_recognition import RecognitionProfile
from iceshelf_capture.native_marks import MarkSearch, MarkWorkError
from iceshelf_capture.recognition import recognize_pdf

MARK = 17.0  # pt, the side length of the testpack corner anchors


def _geometry(dpi: float) -> RasterGeometry:
    """The geometry of a plain A4 raster: MediaBox == CropBox, no rotation."""
    width, height = expected_size((0.0, 0.0, PAGE_W, PAGE_H), 0, dpi)
    return RasterGeometry(
        media_box=(0.0, 0.0, PAGE_W, PAGE_H),
        crop_box=(0.0, 0.0, PAGE_W, PAGE_H),
        rotation_clockwise=0,
        dpi=dpi,
        width_px=width,
        height_px=height,
    )


def _blank(geometry: RasterGeometry) -> Image.Image:
    return Image.new("L", (geometry.width_px, geometry.height_px), 255)


def _draw_square(image: Image.Image, geometry: RasterGeometry, center, size: float) -> None:
    """A filled square at a page-point center, drawn at rendered-pixel precision."""
    x0, y0 = center
    corners = [
        point_to_pixel(geometry, x, y)
        for x, y in (
            (x0 - size / 2, y0 - size / 2),
            (x0 + size / 2, y0 - size / 2),
            (x0 + size / 2, y0 + size / 2),
            (x0 - size / 2, y0 + size / 2),
        )
    ]
    ImageDraw.Draw(image).polygon(corners, fill=0)


def _square_pdf(center, size: float) -> bytes:
    """A one-page A4 PDF holding one solid square at ``center`` (page-points/1)."""
    x, y = center[0] - size / 2, PAGE_H - center[1] - size / 2
    ops = f"0 g {x:.3f} {y:.3f} {size:.3f} {size:.3f} re f"
    with pikepdf.Pdf.new() as pdf:
        page = pdf.add_blank_page(page_size=(PAGE_W, PAGE_H))
        page.obj.Contents = pdf.make_stream(ops.encode("latin-1"))
        buffer = io.BytesIO()
        pdf.save(buffer, deterministic_id=True)
    return buffer.getvalue()


def _render(data: bytes, dpi: float) -> tuple[Image.Image, RasterGeometry]:
    """The first page rendered like the worker does, with its matching geometry."""
    document = pdfium.PdfDocument(data)
    page = document[0]
    try:
        image = page.render(scale=dpi / 72.0, grayscale=True, may_draw_forms=True).to_pil()
    finally:
        page.close()
    document.close()
    geometry = _geometry(dpi)
    assert image.size == (geometry.width_px, geometry.height_px)
    return image.convert("L"), geometry


def test_a_partly_visible_square_is_never_matched_as_a_whole_mark():
    """Only the full extent of a component counts, never the part inside the window."""
    geometry = _geometry(200.0)
    image = _blank(geometry)
    _draw_square(image, geometry, (300.0, 400.0), MARK)
    search = MarkSearch(image, geometry, (MARK,))
    # The square's center lies outside the search radius; only its edge reaches into the
    # window. The clipped centroid would fall inside the radius, but the measured center
    # does not, so the anchor stays missing instead of matching a half-seen blob.
    assert search.find((300.0, 352.0), 40.0, MARK, set()) is None
    # A square that crosses the window border with its center inside is measured whole.
    center, _ = search.find((300.0, 385.0), 16.0, MARK, set())
    assert center == pytest.approx((300.0, 400.0), abs=0.5)


def test_a_thick_hollow_outline_is_rejected():
    """A hollow square passes the overall fill check but fails interior solidness."""
    geometry = _geometry(200.0)
    image = _blank(geometry)
    left, top = point_to_pixel(geometry, 300.0 - 17.0, 400.0 - 17.0)
    right, bottom = point_to_pixel(geometry, 300.0 + 17.0, 400.0 + 17.0)
    # A 34 pt square with a 12.75 pt border: overall fill about 0.9, but the central
    # 50 percent is mostly the white hole, so it cannot be a solid mark.
    ImageDraw.Draw(image).rectangle(
        (left, top, right, bottom), outline=0, width=round(12.75 * geometry.dpi / 72.0)
    )
    search = MarkSearch(image, geometry, (34.0,))
    assert search.find((300.0, 400.0), 48.0, 34.0, set()) is None


def test_a_solid_mark_under_scan_distortion_is_still_accepted():
    """A real solid mark survives the harsh scan simulation: blur, noise, JPEG."""
    distortion = Distortion(
        skew_degrees=3.0,
        shift=(6.0, -4.0),
        blur_radius=0.8,
        noise_amplitude=24.0,
        contrast=0.85,
        jpeg_quality=70,
    )
    scan = simulate(_square_pdf((300.0, 400.0), MARK), [distortion])
    image, geometry = _render(scan, 200.0)
    search = MarkSearch(image, geometry, (MARK,))
    expected = distortion.map((300.0, 400.0), (PAGE_W, PAGE_H))
    center, _ = search.find(expected, 48.0, MARK, set())
    assert center == pytest.approx(expected, abs=1.0)
    # One mark on a page stays far below the per-page work bound.
    assert search.examined_pixels < 20_000


def test_a_mostly_dark_page_hits_the_work_bound():
    """A page beyond the dark-pixel budget raises the work reason instead of timing out."""
    geometry = _geometry(200.0)
    image = _blank(geometry)
    ImageDraw.Draw(image).rectangle(
        (0, 0, geometry.width_px, int(geometry.height_px * 0.4)), fill=0
    )
    with pytest.raises(MarkWorkError, match="dark area"):
        MarkSearch(image, geometry, (MARK,))


def test_a_mostly_dark_page_rejects_the_registration_not_the_job(tmp_path):
    """Through recognize_pdf the work bound is a review reason, never a worker crash."""
    ops = f"0 g 0 0 {PAGE_W:.3f} {PAGE_H * 0.4:.3f} re f"
    with pikepdf.Pdf.new() as pdf:
        page = pdf.add_blank_page(page_size=(PAGE_W, PAGE_H))
        page.obj.Contents = pdf.make_stream(ops.encode("latin-1"))
        buffer = io.BytesIO()
        pdf.save(buffer, deterministic_id=True)
    path = tmp_path / "dark.pdf"
    path.write_bytes(buffer.getvalue())
    profile = RecognitionProfile.model_validate_json(
        json.dumps(
            {
                "name": "synthetic",
                "revision": 1,
                "zones": {
                    "page_size": [PAGE_W, PAGE_H],
                    "anchors": [
                        {
                            "name": f"a{index}",
                            "kind": "mark",
                            "position": [100.0 + index * 50.0, 100.0],
                            "mark_size": MARK,
                            "search_radius": 48.0,
                        }
                        for index in range(3)
                    ],
                    "zones": [{"name": "dummy", "box": [10.0, 10.0, 30.0, 30.0]}],
                    "max_residual": 4.0,
                },
            }
        )
    )
    result = recognize_pdf(path, profile)
    assert [item.kind for item in result.observations] == ["registration"]
    registration = result.observations[0]
    assert registration.value == "rejected"
    assert any("work bound" in reason for reason in registration.review)
