"""Deterministic Form XObject coverage probes and classification work bounds."""

import io

import pikepdf
import pypdfium2 as pdfium
import pytest

from iceshelf_capture import native_ocr
from iceshelf_capture.native_raster import resolve_boxes


def form_pdf(depth=1, images=1):
    with pikepdf.Pdf.new() as pdf:
        page = pdf.add_blank_page(page_size=(200, 300))
        image = pdf.make_stream(b"\x00")
        image.Type = pikepdf.Name.XObject
        image.Subtype = pikepdf.Name.Image
        image.Width = image.Height = 1
        image.ColorSpace = pikepdf.Name.DeviceGray
        image.BitsPerComponent = 8
        obj = image
        for level in range(depth):
            form = pdf.make_stream(b"/I Do\n" * (images if level == 0 else 1))
            form.Type = pikepdf.Name.XObject
            form.Subtype = pikepdf.Name.Form
            form.BBox = [0, 0, 1, 1]
            form.Matrix = [200, 0, 0, 300, 0, 0] if level == depth - 1 else [1, 0, 0, 1, 0, 0]
            form.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(I=obj))
            obj = form
        page.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(F=obj))
        page.Contents = pdf.make_stream(b"/F Do\n")
        output = io.BytesIO()
        pdf.save(output, deterministic_id=True)
        return output.getvalue()


def test_pdfium_nested_bounds_probe():
    with pdfium.PdfDocument(form_pdf()) as document:
        page = document[0]
        try:
            image = next(page.get_objects(filter=[pdfium.raw.FPDF_PAGEOBJ_IMAGE], max_depth=2))
            # PDFium already returns page-space bounds, including the Form /Matrix.
            assert image.get_bounds() == pytest.approx((0, 0, 200, 300))
        finally:
            page.close()


def test_pdfium_nested_form_space_probe():
    with pdfium.PdfDocument(form_pdf(depth=2)) as document:
        page = document[0]
        try:
            image = next(page.get_objects(filter=[pdfium.raw.FPDF_PAGEOBJ_IMAGE], max_depth=3))
            assert image.get_bounds() == pytest.approx((0, 0, 1, 1))
            assert image.container.get_matrix().on_rect(*image.get_bounds()) == pytest.approx(
                (0, 0, 200, 300)
            )
        finally:
            page.close()


@pytest.mark.parametrize("depth", [1, 2, 16])
def test_form_image_covers_cropbox(depth):
    data = form_pdf(depth)
    with pdfium.PdfDocument(data) as document:
        kind, count, coverage = native_ocr.classify(document, 1, boxes=resolve_boxes(data, (1,))[1])
        assert kind == "scanned"
        assert count == 0
        assert coverage >= 0.5


def test_image_limit_is_reviewed_and_conservative(monkeypatch):
    monkeypatch.setattr(native_ocr, "MAX_IMAGE_OBJECTS", 2)
    reasons = []
    data = form_pdf(images=3)
    with pdfium.PdfDocument(data) as document:
        kind, _, coverage = native_ocr.classify(
            document, 1, boxes=resolve_boxes(data, (1,))[1], reasons=reasons
        )
    assert kind == "scanned" and coverage == 1
    assert reasons == [native_ocr.IMAGE_LIMIT]
