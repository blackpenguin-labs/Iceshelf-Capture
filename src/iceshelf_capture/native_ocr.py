"""Child-only PDF page classification, line OCR, and registered zone crops (#11a)."""

import math
from dataclasses import dataclass

import pypdfium2 as pdfium

from iceshelf_capture.errors import CaptureError
from iceshelf_capture.geometry import point_to_pixel, quad_to_points
from iceshelf_capture.models_observation import Engine, Observation, TextSource
from iceshelf_capture.native_raster import visible_crop_box
from iceshelf_capture.native_tesseract import MAX_PAGE_TEXT

MAX_FORM_DEPTH = 16
MAX_IMAGE_OBJECTS = 4096
IMAGE_LIMIT = "Image object bound exceeded; coverage conservatively assumed full"


def _union_area(boxes):
    """Exact union of clipped image-object axis-aligned bounds (overlaps counted once)."""
    area = 0.0
    xs = sorted({x for box in boxes for x in (box[0], box[2])})
    for left, right in zip(xs, xs[1:], strict=False):
        intervals = sorted((b[1], b[3]) for b in boxes if b[0] < right and b[2] > left)
        end = -math.inf
        for bottom, top in intervals:
            area += (right - left) * max(0, top - max(bottom, end))
            end = max(end, top)
    return area


def classify(document, number, *, boxes, reasons=None):
    """Page class, character count and image coverage of a 1-based page.

    ``boxes`` are the page's effective MediaBox and CropBox (``native_raster.page_boxes``),
    which may be inherited from the page tree (#209).
    """
    page = document[number - 1]
    try:
        text = page.get_textpage()
        try:
            count = text.count_chars()
        finally:
            text.close()
        # PDFium renders and clips the page to the visible intersection of the
        # CropBox and the MediaBox, so coverage is measured over that region (#19);
        # the raw CropBox may extend far beyond the displayed page.
        x0, y0, x1, y1 = visible_crop_box(*boxes)
        if x1 <= x0 or y1 <= y0:
            raise CaptureError("The CropBox has no visible intersection with the MediaBox.")
        boxes = []
        overflow = False
        # PDFium folds the immediate Form /Matrix into child objects, but nested
        # bounds still need ancestor object matrices. Enter sixteen forms:
        # pypdfium2 descends only while level < max_depth - 1.
        for index, obj in enumerate(
            page.get_objects(filter=[pdfium.raw.FPDF_PAGEOBJ_IMAGE], max_depth=MAX_FORM_DEPTH + 1)
        ):
            if index >= MAX_IMAGE_OBJECTS:
                overflow = True
                if reasons is not None:
                    reasons.append(IMAGE_LIMIT)
                break
            a, b, c, d = obj.get_bounds()
            points = [(a, b), (c, b), (c, d), (a, d)]
            container = obj.container
            while container is not None:
                matrix = container.get_matrix()
                points = [matrix.on_point(*point) for point in points]
                container = container.container
            a, b = min(p[0] for p in points), min(p[1] for p in points)
            c, d = max(p[0] for p in points), max(p[1] for p in points)
            box = (max(a, x0), max(b, y0), min(c, x1), min(d, y1))
            if box[0] < box[2] and box[1] < box[3]:
                boxes.append(box)
        coverage = 1.0 if overflow else min(1.0, _union_area(boxes) / ((x1 - x0) * (y1 - y0)))
        kind = (
            ("hybrid" if coverage >= 0.5 else "native")
            if count
            else ("scanned" if coverage >= 0.5 else "empty")
        )
        return kind, count, coverage
    finally:
        page.close()


def line_observations(
    engine, image, geometry, context, *, offset=(0, 0), zone=False, orientation=0, read=None
):
    """Line observations of an upright image, or of its earlier reading ``read``."""
    lines, reasons = engine.read(image, geometry.dpi, zone=zone) if read is None else read
    observations = []
    for line in lines:
        x0, y0, x1, y1 = line.box
        dx, dy = offset
        from iceshelf_capture.native_geometry import original_pixel

        corners = ((x0 + dx, y0 + dy), (x1 + dx, y0 + dy), (x1 + dx, y1 + dy), (x0 + dx, y1 + dy))
        polygon = quad_to_points(
            geometry,
            tuple(
                original_pixel(p, geometry.width_px, geometry.height_px, orientation)
                for p in corners
            ),
        )
        review = (
            ("OCR line below minimum confidence",)
            if line.confidence < context.profile.ocr.min_confidence
            else ()
        )
        observations.append(
            Observation(
                kind="ocr_text",
                source_page_id=context.page_id,
                source_sha256=context.source_sha256,
                engine=engine.engine,
                profile=context.profile_ref,
                raster=geometry,
                location=polygon,
                value=line.text,
                confidence=line.confidence,
                review=review,
            )
        )
    return observations, reasons


@dataclass(frozen=True)
class PageSelection:
    """The measured page class and whether the profile lets OCR read this page."""

    page_class: str
    character_count: int
    image_coverage: float
    selected: bool
    review: tuple[str, ...]


def select_page(document, geometry, context) -> PageSelection:
    rules = context.profile.ocr
    classification_review = []
    # The rendered page's geometry holds its resolved MediaBox and visible region.
    kind, count, coverage = classify(
        document,
        context.page_number,
        boxes=(geometry.media_box, geometry.crop_box),
        reasons=classification_review,
    )
    selected = (
        rules.pages == "all"
        or kind == "scanned"
        or (rules.pages == "scanned_and_hybrid" and kind == "hybrid")
    )
    return PageSelection(kind, count, coverage, selected, tuple(classification_review))


def read_page(selection, image, geometry, context, engine, *, orientation=0, read=None):
    selected = selection.selected
    lines, reasons = (
        line_observations(engine, image, geometry, context, orientation=orientation, read=read)
        if selected
        else ([], ())
    )
    source = Observation(
        kind="text_source",
        source_page_id=context.page_id,
        source_sha256=context.source_sha256,
        engine=engine.engine,
        profile=context.profile_ref,
        raster=geometry,
        text_source=TextSource(
            page_class=selection.page_class,
            character_count=selection.character_count,
            image_coverage=selection.image_coverage,
            decision="ocr" if selected else "text_layer",
            status="complete" if selected else "not_required",
            orientation_applied=orientation,
        ),
        review=(*selection.review, *reasons),
    )
    return [source, *lines]


def read_zone(image, geometry, context, polygon, name, engine, *, orientation=0):
    from iceshelf_capture.native_geometry import original_pixel

    pixels = [point_to_pixel(geometry, *point) for point in polygon]
    # Invert original_pixel using the upright raster's dimensions and the reverse turn.
    pixels = [original_pixel(p, image.width, image.height, (-orientation) % 360) for p in pixels]
    left = max(0, math.floor(min(p[0] for p in pixels)))
    top = max(0, math.floor(min(p[1] for p in pixels)))
    right = min(image.width, math.ceil(max(p[0] for p in pixels)))
    bottom = min(image.height, math.ceil(max(p[1] for p in pixels)))
    if right <= left or bottom <= top:
        lines, reasons = [], ("OCR zone lies outside raster",)
    else:
        crop = image.crop((left, top, right, bottom))
        from PIL import Image, ImageDraw

        # Even without a cardinal turn, the registered polygon may still be skewed.
        mask = Image.new("L", crop.size, 0)
        ImageDraw.Draw(mask).polygon([(x - left, y - top) for x, y in pixels], fill=255)
        crop = Image.composite(crop, Image.new(crop.mode, crop.size, "white"), mask)
        lines, reasons = line_observations(
            engine,
            crop,
            geometry,
            context,
            offset=(left, top),
            zone=True,
            orientation=orientation,
        )
    kept = []
    length = 0
    for line in lines:
        size = len(line.value) + bool(kept)
        if length + size > MAX_PAGE_TEXT:
            reasons = (*reasons, "OCR zone text bound exceeded")
            break
        kept.append(line.value)
        length += size
    value = "\n".join(kept)
    review = tuple(dict.fromkeys((*reasons, *(r for line in lines for r in line.review))))
    return Observation(
        kind="zone_text",
        source_page_id=context.page_id,
        source_sha256=context.source_sha256,
        engine=Engine.model_validate(
            {**engine.engine.model_dump(), "parameters": {**engine.engine.parameters, "zone": name}}
        ),
        profile=context.profile_ref,
        raster=geometry,
        location=polygon,
        value=value,
        confidence=sum(line.confidence for line in lines) / len(lines) if lines else None,
        review=review,
    )
