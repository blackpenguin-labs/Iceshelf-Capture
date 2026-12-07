"""Child-only ink measurement of displayed pages (``ink/1``, see ``models_blank``)."""

from pathlib import Path

import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c
from PIL import ImageFilter

from iceshelf_capture.errors import CaptureError, output_invalid
from iceshelf_capture.models_blank import InkSet, PageInk
from iceshelf_capture.native_raster import (
    PageBoxes,
    RasterBudget,
    open_document,
    pdfium_engine,
    render_page,
    resolve_boxes,
)
from iceshelf_capture.pdf_io import _snapshot
from iceshelf_capture.publication import sha256
from iceshelf_capture.worker_protocol import WorkerRequest

DPI = 100.0
MARGIN = 0.03
# A 3x3 box filter spreads a speck and keeps its total, so a thin pen line stays connected where a
# median filter would erase it. Delta 8 finds a dark 0.1 mm line and a faint 0.2 mm curve.
INK_DELTA = 8
# Above this share the page plainly has content; tracing its components would cost time only.
MAX_TRACED_SHARE = 0.01


def largest_extent(pixels: set[int], width: int) -> int:
    """Largest bounding-box side of any 8-connected component of the given pixel indices."""
    seen: set[int] = set()
    largest = 0
    for start in pixels:
        if start in seen:
            continue
        seen.add(start)
        stack = [start]
        x0 = x1 = start % width
        y0 = y1 = start // width
        while stack:
            pixel = stack.pop()
            x, y = pixel % width, pixel // width
            x0, x1, y0, y1 = min(x0, x), max(x1, x), min(y0, y), max(y1, y)
            for dy in (-1, 0, 1):
                for dx in (-1, 0, 1):
                    other = x + dx
                    neighbor = (y + dy) * width + other
                    if 0 <= other < width and neighbor in pixels and neighbor not in seen:
                        seen.add(neighbor)
                        stack.append(neighbor)
        largest = max(largest, x1 - x0 + 1, y1 - y0 + 1)
    return largest


def _median_level(histogram: list[int], total: int) -> int:
    seen = 0
    for level, count in enumerate(histogram):
        seen += count
        if seen * 2 >= total:
            return level
    raise output_invalid("raster_empty")


def measure_image(image) -> tuple[int, float, int | None]:
    """Background level, ink share, and largest ink extent of one grayscale page image."""
    width, height = image.size
    cropped = image.crop(
        (
            int(width * MARGIN),
            int(height * MARGIN),
            int(width * (1 - MARGIN)),
            int(height * (1 - MARGIN)),
        )
    ).filter(ImageFilter.BoxBlur(1))
    histogram = cropped.histogram()
    total = sum(histogram)
    background = _median_level(histogram, total)
    ink = sum(count for level, count in enumerate(histogram) if abs(level - background) > INK_DELTA)
    share = ink / total
    if share > MAX_TRACED_SHARE:
        return background, share, None
    pixels = {
        index
        for index, level in enumerate(cropped.tobytes())
        if abs(level - background) > INK_DELTA
    }
    return background, share, largest_extent(pixels, cropped.size[0])


def _page_ink(
    document, number: int, digest: str, budget: RasterBudget, boxes: PageBoxes
) -> PageInk:
    image, _ = render_page(document, number, DPI, budget, boxes=boxes)
    background, share, extent = measure_image(image)
    page = document[number - 1]
    try:
        text = page.get_textpage()
        try:
            chars = text.count_chars()
        finally:
            text.close()
        annotations = pdfium_c.FPDFPage_GetAnnotCount(page.raw)
    finally:
        page.close()
    return PageInk(
        source_page_id=f"sha256:{digest}:page:{number}",
        background=background,
        ink_share=share,
        largest_extent_px=extent,
        text_chars=chars,
        annotations=annotations,
    )


def measure(request: WorkerRequest) -> InkSet:
    data = _snapshot(Path(request.input_path))
    digest = sha256(data)
    try:
        document = open_document(data)
    except pdfium.PdfiumError:
        raise CaptureError("The PDF was rejected by the renderer.") from None
    budget = RasterBudget()
    try:
        boxes = resolve_boxes(data, request.pages)
        pages = tuple(
            _page_ink(document, number, digest, budget, boxes[number]) for number in request.pages
        )
    finally:
        document.close()
    return InkSet(source_sha256=digest, engine=pdfium_engine(), pages=pages)
