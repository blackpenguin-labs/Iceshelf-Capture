"""Child-only page rendering with the ADR 0002 raster limits (S1c.0).

Pages are rendered as displayed (CropBox, effective rotation applied) in 8-bit grayscale,
or in RGB for the deskew foreground test, which must see colored content.
The geometry comes from the page's effective MediaBox and CropBox as QPDF resolves them
through the page tree (#209), the source the plan side reads too; PDFium renders, and a
raster whose size differs from that geometry is refused, so ``geometry.pixel_to_point``
matches the rendered pixels. Never import this module in the parent process.
"""

import io
import math
import struct
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal

import pikepdf
import pypdfium2 as pdfium
from PIL import Image

from iceshelf_capture.errors import CaptureError, IsolationError, output_invalid
from iceshelf_capture.geometry import Box, RasterGeometry, expected_size
from iceshelf_capture.limits import MAX_DPI, MAX_JOB_PIXELS, MAX_PAGE_PIXELS, MAX_SIDE_PX
from iceshelf_capture.models_observation import Engine
from iceshelf_capture.native_page_values import INVALID_BOX, crop_box, media_box

PageBoxes = tuple[Box, Box]  # a page's effective (MediaBox, CropBox) in user space

# pypdfium2 leaves this origin out of its version string; every other binary is named.
DEFAULT_ORIGIN = "pdfium-binaries"


def pdfium_build(info) -> tuple[str, dict[str, str]]:
    """PDFium's version and the provenance of a non-default binary, from ``PDFIUM_INFO``.

    pypdfium2's own string appends feature flags and the origin (``159.0.8149.0:V8,XFA``,
    ``159.0.8149.0@sourcebuild-toolchained``); ``,`` and ``@`` are not ``Engine.version``
    characters (#185). The version is therefore the numeric tag, with pypdfium2's
    ``+commits.hash`` for an untagged build, and flags and origin are engine parameters.
    A pdfium-binaries build without flags has none and keeps its earlier engine identity.
    A build with a single flag used to report a valid ``159.0.8149.0:V8``; its identity changes.
    """
    version = ".".join(str(part) for part in info.api_tag)
    if info.n_commits > 0:
        version += f"+{info.n_commits}.{info.hash}"
    build = {}
    if info.flags:
        build["flags"] = ",".join(info.flags)
    if info.origin != DEFAULT_ORIGIN:
        build["origin"] = info.origin
    return version, build


def pdfium_engine(name: str = "pdfium", parameters: dict[str, str] | None = None) -> Engine:
    """The evidence engine of a PDFium reader; ``parameters`` are the reader's own."""
    version, build = pdfium_build(pdfium.version.PDFIUM_INFO)
    return Engine(name=name, version=version, parameters={**(parameters or {}), **build})


@dataclass
class RasterBudget:
    """Pixel budget shared by every render of one worker job."""

    remaining: int = MAX_JOB_PIXELS

    def take(self, pixels: int) -> None:
        if pixels > self.remaining:
            raise IsolationError("RESOURCE_LIMIT", "Raster pixel budget for this job exceeded.")
        self.remaining -= pixels


def open_document(data: bytes) -> pdfium.PdfDocument:
    return pdfium.PdfDocument(data)


def visible_crop_box(media_box: Box, crop_box: Box) -> Box:
    """The effective visible bounds: the CropBox intersected with the MediaBox (#19).

    PDFium renders and clips the displayed page to this intersection (its page
    bounding box), so raster sizing and point<->pixel conversion must use it, not the
    raw CropBox, which may extend beyond the MediaBox. The result is empty (x1 <= x0
    or y1 <= y0) when the boxes do not overlap; callers reject such pages.
    """
    return (
        max(media_box[0], crop_box[0]),
        max(media_box[1], crop_box[1]),
        min(media_box[2], crop_box[2]),
        min(media_box[3], crop_box[3]),
    )


def _single(value) -> float:
    """One box coordinate at single precision, the precision PDFium stores and renders with."""
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise CaptureError(INVALID_BOX)
    try:
        (single,) = struct.unpack("f", struct.pack("f", float(value)))
    except OverflowError:
        raise CaptureError(INVALID_BOX) from None
    if not math.isfinite(single):
        raise CaptureError(INVALID_BOX)
    return single


def _box(value) -> Box:
    if not isinstance(value, pikepdf.Array) or len(value) != 4:
        raise CaptureError(INVALID_BOX)
    x0, y0, x1, y1 = (_single(item) for item in value)
    return (x0, y0, x1, y1)


def page_boxes(page: pikepdf.Page) -> PageBoxes:
    """The page's effective MediaBox and CropBox, inherited through the page tree (#209).

    PDFium's page-level getters read only the page dictionary and fall back to US Letter,
    while its renderer follows the page tree; QPDF follows it as well and defaults a missing
    CropBox to the MediaBox. The coordinates keep their written order (an inverted box is
    refused later as empty) and are rounded to single precision, so a page that carries its
    own boxes gets exactly the values PDFium's getters return for it.
    """
    media_box(page), crop_box(page)  # refuses a value the accessors below cannot read
    return _box(page.mediabox), _box(page.cropbox)


def resolve_boxes(data: bytes, pages: Iterable[int]) -> dict[int, PageBoxes]:
    """The boxes of the given 1-based pages: QPDF reads the original bytes once, read-only.

    The bytes are opened like the plan side opens them (no repair), so an input QPDF cannot
    read is refused here instead of being measured from PDFium's view alone.
    """
    with pikepdf.open(io.BytesIO(data), attempt_recovery=False) as pdf:
        count = len(pdf.pages)
        boxes = {}
        for number in pages:
            if not 1 <= number <= count:
                raise CaptureError(f"Page {number} does not exist.")
            boxes[number] = page_boxes(pdf.pages[number - 1])
        return boxes


def page_geometry(page: pdfium.PdfPage, dpi: float, boxes: PageBoxes) -> RasterGeometry:
    """Geometry of a displayed render at ``dpi`` from the page's resolved ``boxes``.

    The raster limits are checked first. The rotation is PDFium's, which follows the page
    tree for ``/Rotate``.
    """
    if not 0 < dpi <= MAX_DPI:
        raise CaptureError(f"Render DPI must be in (0, {MAX_DPI:g}].")
    media, crop = boxes
    if crop[2] <= crop[0] or crop[3] <= crop[1]:
        raise CaptureError("Page has an empty CropBox.")
    visible = visible_crop_box(media, crop)
    if visible[2] <= visible[0] or visible[3] <= visible[1]:
        raise CaptureError("The CropBox has no visible intersection with the MediaBox.")
    rotation = page.get_rotation() % 360
    try:
        width, height = expected_size(visible, rotation, dpi)
    except OverflowError:
        width = height = math.inf
    if max(width, height) > MAX_SIDE_PX or width * height > MAX_PAGE_PIXELS:
        raise IsolationError("RESOURCE_LIMIT", "Page raster exceeds the per-page pixel limit.")
    return RasterGeometry(
        media_box=media,
        crop_box=visible,
        rotation_clockwise=rotation,
        dpi=dpi,
        width_px=width,
        height_px=height,
    )


def render_page(
    document: pdfium.PdfDocument,
    page_number: int,
    dpi: float,
    budget: RasterBudget,
    *,
    boxes: PageBoxes,
    color: bool = False,
) -> tuple[Image.Image, RasterGeometry]:
    """Render one 1-based page (grayscale, or RGB with ``color``); limits first.

    ``boxes`` are the page's resolved boxes (``page_boxes``). PDFium must render exactly
    the raster they describe: when the two parsers disagree, the render is refused.
    """
    if not 1 <= page_number <= len(document):
        raise CaptureError(f"Page {page_number} does not exist.")
    page = document[page_number - 1]
    try:
        geometry = page_geometry(page, dpi, boxes)
        budget.take(geometry.width_px * geometry.height_px)
        image = page.render(scale=dpi / 72.0, grayscale=not color, may_draw_forms=True).to_pil()
    finally:
        page.close()
    if image.size != (geometry.width_px, geometry.height_px):
        raise output_invalid("raster_size")
    return (image if color else image.convert("L")), geometry
