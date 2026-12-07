"""Shared synthetic deskew fixtures: small image-only scanned pages (#12)."""

import io

import pikepdf
from PIL import Image

PAGE = (595.2756, 841.8898)  # A4 user-space points
FIXTURE_DPI = 150
SKEW = 2.5


def image_page(fill, *, mode="L", page=PAGE, dpi=FIXTURE_DPI, quality=92):
    """A one-page image-only PDF (page class ``scanned``) whose raster ``fill`` draws.

    The image covers the whole page, so the page classifies as scanned. ``fill`` draws
    ink in image pixel coordinates (top-left origin, y down); a note at the bottom-left
    of the displayed page sits in the bottom-left of the raster.
    """
    size = (round(page[0] * dpi / 72), round(page[1] * dpi / 72))
    background = 255 if mode == "L" else (255, 255, 255)
    image = Image.new(mode, size, background)
    fill(image)
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", quality=quality)
    with pikepdf.Pdf.new() as pdf:
        stream = pdf.make_stream(buffer.getvalue())
        stream.Type, stream.Subtype = pikepdf.Name.XObject, pikepdf.Name.Image
        stream.Width, stream.Height = image.size
        stream.ColorSpace = pikepdf.Name.DeviceGray if mode == "L" else pikepdf.Name.DeviceRGB
        stream.BitsPerComponent = 8
        stream.Filter = pikepdf.Name.DCTDecode
        new = pdf.add_blank_page(page_size=page)
        new.obj.Resources = pikepdf.Dictionary(
            XObject=pikepdf.Dictionary(Scan=pdf.make_indirect(stream))
        )
        new.obj.Contents = pdf.make_stream(
            f"q {page[0]:.4f} 0 0 {page[1]:.4f} 0 0 cm /Scan Do Q".encode("ascii")
        )
        out = io.BytesIO()
        pdf.save(out, deterministic_id=True)
    return out.getvalue()


def center_block(image, size=400, value=0):
    """A dark square well inside the page, so it survives any small rotation."""
    width, height = image.size
    box = (
        width // 2 - size // 2,
        height // 2 - size // 2,
        width // 2 + size // 2,
        height // 2 + size // 2,
    )
    image.paste(value, box)


def corner_note(image, extent=100, value=180):
    """A note touching the raster's bottom-left corner, the displayed page's bottom-left.

    The +2.5 degree deskew rotation about the CropBox center moves this corner about
    18 pt past the left edge, far beyond the 2 pt truncation tolerance, while the
    centered block stays well inside.
    """
    width, height = image.size
    image.paste(value, (0, height - extent, extent, height))


def tiny_page(fill, *, mode="L", quality=92):
    """A small scanned page (100 x 100 pt), cheap to render for many-output batches."""
    return image_page(fill, mode=mode, page=(100.0, 100.0), dpi=72, quality=quality)
