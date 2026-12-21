"""Child-only deskew page validation and rendered ink verification (#12b).

``check`` re-inventories every staged source, validates the plan, and proves for each
deskewed occurrence that /Annots is absent or an empty array (otherwise rejecting
with ``annotations`` before geometry), the page class is ``scanned`` or ``hybrid``, the original
program is balanced, and no foreground would leave the CropBox when the matrix is
applied. For compose (``fit_scale``) it first fits the page: the largest scale in
``[min_fit_scale, 1]`` that keeps the foreground inside the CropBox, re-checked with
the exact written matrix (#71). It reports per-occurrence provenance (matrix, P/S hashes,
expected page digest) and the truncation margin, so the parent raises the page-naming
error. ``verify`` is the fresh post-apply verification: exact P and S, middle streams
hashing with the MediaBox to the source page digest, and a fixed-DPI rendering comparison
showing no lost ink.

The foreground test renders pages in RGB at ``deskew.CHECK_DPI``: the paper level is the
``deskew.PAPER_PERCENTILE`` percentile of the luminance, and a pixel is foreground when
it is at least ``deskew.PAPER_MARGIN_GRAY`` darker than that level or its channel spread
reaches ``deskew.MIN_COLOR_SPREAD``. Light-gray and colored margin content therefore
counts like dark ink; a page without a clear paper level (below
``deskew.MIN_PAPER_LEVEL``) is rejected with the ``uncertain_paper`` reason instead of
being judged on an unreliable foreground. The truncation check maps, per raster row,
only the row's first and last foreground pixel through the matrix: the row's ink lies
on the segment between the two transformed endpoints, and the expanded CropBox is convex,
so both endpoints inside proves the whole row inside. The ink pixel budget of ADR 0002
bounds the work; a batch whose deskewed pages exceed it fails closed.
"""

import hashlib
import math
from contextlib import ExitStack
from pathlib import Path

import pikepdf
import pypdfium2 as pdfium
from PIL import ImageChops

from iceshelf_capture import deskew
from iceshelf_capture.batch_planning import validate_batch_plan
from iceshelf_capture.deskew import CHECK_DPI, CROP_TOLERANCE_PT
from iceshelf_capture.errors import CaptureError, output_invalid
from iceshelf_capture.geometry import pixel_to_point
from iceshelf_capture.models_batch import DeskewRecordV6, PlanV4, PlanV5, PlanV6
from iceshelf_capture.native_deskew_annotations import _has_annotations, annotated_pages
from iceshelf_capture.native_deskew_mapping import (
    _check_foreground_inside_crop,
    mapped_foreground_ok,
)
from iceshelf_capture.native_deskew_preservation import check_page_bound, expected_pdf
from iceshelf_capture.native_ocr import classify
from iceshelf_capture.native_ops import (
    _inventory,
    _open,
    content_streams,
    crop_box,
    page_digest,
    wrapped_page_digest,
)
from iceshelf_capture.native_raster import (
    PageBoxes,
    RasterBudget,
    open_document,
    page_boxes,
    render_page,
    visible_crop_box,
)
from iceshelf_capture.native_textlayer_state import balanced
from iceshelf_capture.publication import canonical_json, sha256
from iceshelf_capture.worker_protocol import (
    DeskewBatchResult,
    DeskewPageResult,
    EngineVersions,
    WorkerRequest,
)

# Byte value 1 marks foreground in the translated 0/255 mask; keeps the row scans in C.
_MASK_MARK = bytes(1 if value >= 128 else 0 for value in range(256))
_INK_MARK = b"\x01"


def _snapshot(path: Path) -> bytes:
    # Same bound as the transform worker: batch inputs are capped at 128 MiB each.
    from iceshelf_capture.pdf_io import _snapshot as read

    return read(path)


def _visible_bounds(page: pikepdf.Page) -> tuple[float, float, float, float]:
    """The page's effective visible bounds: CropBox intersected with MediaBox (#19).

    PDFium renders and clips the displayed page to this intersection, so truncation
    margins and the fit search measure against it. The recorded deskew matrix stays
    anchored at the declared CropBox, which the P wrapper, the manifest provenance, and
    ``native_ops.wrap_deskew`` all reproduce from that box.
    """
    media = tuple(float(value) for value in page.mediabox)
    return visible_crop_box(media, crop_box(page))


def _fit_visible_scale(
    degrees: float, bounds, visible, points: list[tuple[float, float]], min_fit_scale: float
) -> tuple[float, float]:
    """Largest quantized scale in [min_fit_scale, 1] whose recorded matrix stays visible.

    The recorded matrix is anchored at the declared CropBox (``bounds``) while the
    foreground must stay inside the visible intersection (``visible``), so the closed
    form of ``deskew.fit_scale`` (which ties the anchor to the margin box) cannot be
    used: every candidate scale is checked with its exact recorded matrix.
    """
    quantum = 10**deskew.SCALE_DECIMALS
    margin = -math.inf
    for step in range(quantum, round(min_fit_scale * quantum) - 1, -1):
        scale = step / quantum
        matrix = deskew.deskew_matrix(degrees, bounds, scale)
        margin = round(min(deskew.margin_pt(matrix, visible, point) for point in points), 3)
        if margin >= -CROP_TOLERANCE_PT:
            return scale, margin
    return min_fit_scale, margin


def _base_result(item, degrees: float, scale: float, page: pikepdf.Page) -> DeskewPageResult:
    bounds = crop_box(page)
    matrix = deskew.deskew_matrix(degrees, bounds, scale)
    prefix = deskew.prefix_stream(matrix)
    return DeskewPageResult(
        occurrence_id=item.occurrence.occurrence_id,
        accepted=True,
        degrees=degrees,
        scale=scale,
        matrix=matrix,
        crop_box=bounds,
        prefix_sha256=sha256(prefix),
        suffix_sha256=sha256(deskew.SUFFIX),
        expected_digest=wrapped_page_digest(page, prefix),
        margin_pt=None,
    )


def _paper_level(gray) -> int:
    """The paper level: the ``PAPER_PERCENTILE`` percentile of the rendered luminance."""
    histogram = gray.histogram()
    rank = math.ceil(sum(histogram) * deskew.PAPER_PERCENTILE / 100)
    cumulative = 0
    for level, count in enumerate(histogram):
        cumulative += count
        if cumulative >= rank:
            return level
    return 255


def foreground(image) -> tuple:
    """The render's binary foreground mask (0/255) and the estimated paper level.

    The render is RGB: a pixel is foreground when it is clearly darker than the paper
    level (a light-gray margin note) or clearly colored, meaning its channel spread
    max(R,G,B) - min(R,G,B) reaches ``MIN_COLOR_SPREAD`` (a colored stamp), so near-edge
    content the rotation would cut is never invisible to the truncation check.
    """
    gray = image.convert("L")
    paper = _paper_level(gray)
    mask = gray.point(lambda value: 255 if value <= paper - deskew.PAPER_MARGIN_GRAY else 0)
    if image.mode == "RGB":
        r, g, b = image.split()
        spread = ImageChops.subtract(
            ImageChops.lighter(ImageChops.lighter(r, g), b),
            ImageChops.darker(ImageChops.darker(r, g), b),
        )
        colored = spread.point(lambda value: 255 if value >= deskew.MIN_COLOR_SPREAD else 0)
        mask = ImageChops.lighter(mask, colored)
    return mask, paper


def _ink_points(
    document: pdfium.PdfDocument, page_number: int, budget: RasterBudget, boxes: PageBoxes
) -> tuple[list[tuple[float, float]], int]:
    """(User-space first and last foreground point of every raster row, the paper level).

    The render is RGB and ink is the foreground mask, so light-gray and colored margin
    content counts like dark ink. A transform keeps a row's ink inside the (convex)
    expanded CropBox exactly when it keeps both endpoints inside.
    """
    image, geometry = render_page(document, page_number, CHECK_DPI, budget, boxes=boxes, color=True)
    mask, paper = foreground(image)
    data = mask.tobytes().translate(_MASK_MARK)
    width, height = mask.size
    media = geometry.media_box
    points = []
    for y in range(height):
        row = data[y * width : (y + 1) * width]
        first = row.find(_INK_MARK)
        if first < 0:
            continue
        for x in (first, row.rfind(_INK_MARK)):
            point = pixel_to_point(geometry, x, y)
            points.append((media[0] + point[0], media[3] - point[1]))
    return points, paper


def _annotation_rejection(item) -> DeskewPageResult:
    # Rejected occurrences have no transform provenance. Finite placeholders satisfy
    # the worker record even when the page's geometry/content cannot be evaluated.
    return DeskewPageResult(
        occurrence_id=item.occurrence.occurrence_id,
        accepted=False,
        reason="annotations",
        degrees=item.deskew_degrees,
        scale=item.deskew_scale,
        matrix=(1, 0, 0, 1, 0, 0),
        crop_box=(0, 0, 0, 0),
        prefix_sha256=sha256(b""),
        suffix_sha256=sha256(b""),
        expected_digest=sha256(b""),
    )


def _annotation_evidence(snapshots, pdfs, resolved):
    needed = {item.input_index for pages in resolved for item in pages if item.deskew_degrees}
    return {index: annotated_pages(snapshots[index], len(pdfs[index].pages)) for index in needed}


def check(request: WorkerRequest) -> DeskewBatchResult:
    """Validate every deskewed occurrence of a plan/4 through plan/6 against its staged sources.

    With ``request.fit_scale`` (compose) the worker computes the largest scale in
    ``[min_fit_scale, 1]`` at which the foreground fits and re-checks the page with the
    exact matrix of that scale; otherwise (Apply) the plan's own scale is checked as bound.
    """
    plan = request.batch_plan
    assert plan is not None
    results: list[DeskewPageResult] = []
    with ExitStack() as stack:
        pdfs: list[pikepdf.Pdf] = []
        documents: list[pdfium.PdfDocument] = []
        inventories = []
        snapshots = []
        for path in request.input_paths:
            data = _snapshot(Path(path))
            snapshots.append(data)
            pdf = stack.enter_context(_open(data))
            pdfs.append(pdf)
            documents.append(stack.enter_context(open_document(data)))
            inventories.append(_inventory(pdf, data))
        if tuple(inventories) != request.expected_inventories:
            raise CaptureError("Source inventory changed.")
        resolved = validate_batch_plan(plan, inventories)
        annotated = _annotation_evidence(snapshots, pdfs, resolved)
        budget = RasterBudget()
        for pages in resolved:
            for item in pages:
                if not item.deskew_degrees:
                    continue
                page = pdfs[item.input_index].pages[item.source.page_number - 1]
                if annotated[item.input_index][item.source.page_number - 1] or _has_annotations(
                    page.obj
                ):
                    results.append(_annotation_rejection(item))
                    continue
                result = _base_result(item, item.deskew_degrees, item.deskew_scale, page)
                boxes = page_boxes(page)
                page_class, _, _ = classify(
                    documents[item.input_index], item.source.page_number, boxes=boxes
                )
                if page_class not in ("scanned", "hybrid"):
                    results.append(
                        result.model_copy(update={"accepted": False, "reason": "page_class"})
                    )
                    continue
                if not balanced(page):
                    results.append(
                        result.model_copy(update={"accepted": False, "reason": "unbalanced"})
                    )
                    continue
                points, paper = _ink_points(
                    documents[item.input_index], item.source.page_number, budget, boxes
                )
                if paper < deskew.MIN_PAPER_LEVEL:
                    results.append(
                        result.model_copy(update={"accepted": False, "reason": "uncertain_paper"})
                    )
                    continue
                visible = _visible_bounds(page)
                if not points:
                    # No ink at all: any ink this page could gain stays within half the
                    # smaller visible side.
                    margin = min(visible[2] - visible[0], visible[3] - visible[1]) / 2
                elif request.fit_scale:
                    # The fit must keep the exact recorded matrix (anchored at the
                    # declared CropBox) inside the visible intersection.
                    if visible == result.crop_box:
                        scale, margin = deskew.fit_scale(
                            item.deskew_degrees, result.crop_box, points, request.min_fit_scale
                        )
                    else:
                        scale, margin = _fit_visible_scale(
                            item.deskew_degrees,
                            result.crop_box,
                            visible,
                            points,
                            request.min_fit_scale,
                        )
                    result = _base_result(item, item.deskew_degrees, scale, page)
                else:
                    margin = round(
                        min(deskew.margin_pt(result.matrix, visible, p) for p in points), 3
                    )
                if margin < -CROP_TOLERANCE_PT:
                    update = {
                        "accepted": False,
                        "reason": "truncation",
                        "margin_pt": round(margin, 3),
                    }
                else:
                    update = {"margin_pt": round(margin, 3)}
                results.append(result.model_copy(update=update))
    return DeskewBatchResult(pages=tuple(results))


def verify(request: WorkerRequest) -> EngineVersions:
    """Fresh verification of every deskewed derivative page against its source page."""
    from iceshelf_capture.artifact_store import _read

    plan = request.batch_plan
    assert plan is not None
    source_count = len(plan.inputs)
    with ExitStack() as stack:
        source_pdfs: list[pikepdf.Pdf] = []
        source_documents: list[pdfium.PdfDocument] = []
        inventories = []
        snapshots = []
        for path in request.input_paths[:source_count]:
            data = _snapshot(Path(path))
            snapshots.append(data)
            pdf = stack.enter_context(_open(data))
            source_pdfs.append(pdf)
            source_documents.append(stack.enter_context(open_document(data)))
            inventories.append(_inventory(pdf, data))
        resolved = validate_batch_plan(plan, inventories)
        annotated = _annotation_evidence(snapshots, source_pdfs, resolved)
        derivative_pdfs: list[pikepdf.Pdf] = []
        derivative_documents: list[pdfium.PdfDocument] = []
        for path in request.input_paths[source_count:]:
            data = _read(Path(path), request.limits.file_size_bytes)
            derivative_pdfs.append(stack.enter_context(_open(data)))
            derivative_documents.append(stack.enter_context(open_document(data)))
        budget = RasterBudget()
        for index, pages in enumerate(resolved):
            if not any(item.deskew_degrees for item in pages):
                continue
            expected = expected_pdf(stack, source_pdfs, pages, plan.outputs[index].file_name)
            for item in pages:
                if not item.deskew_degrees:
                    continue
                _verify_page(
                    item,
                    source_pdfs[item.input_index],
                    source_documents[item.input_index],
                    derivative_pdfs[index],
                    derivative_documents[index],
                    budget,
                    expected.pages[item.occurrence.output_page_number - 1],
                    annotated[item.input_index][item.source.page_number - 1],
                )
    return EngineVersions(pikepdf=pikepdf.__version__, qpdf=pikepdf.__libqpdf_version__)


def provenance(request: WorkerRequest) -> EngineVersions:
    """Validate manifest/4 through /6 deskew provenance against the actual run output pages.

    For every deskewed occurrence, in plan order: the first and last content streams
    must hash to the record's P/S SHA-256 (with S exactly the deskew suffix), the
    record's angle must match the plan occurrence, and the effective CropBox of the
    run page with that angle must reproduce the record's matrix exactly, together
    with the wrapper the matrix writes. Text-layer planning calls this fresh worker
    before it maps any OCR quad through the record.
    """
    from iceshelf_capture.artifact_store import _read

    plan = request.batch_plan
    records = request.deskew_records
    assert plan is not None and isinstance(plan, PlanV4)
    scaled = isinstance(plan, PlanV5 | PlanV6)
    expected = [
        (output_index, page_number, occurrence)
        for output_index, output in enumerate(plan.outputs)
        for page_number, occurrence in enumerate(output.pages, 1)
        if occurrence.deskew_degrees
    ]
    if len(expected) != len(records):
        raise output_invalid("deskew_provenance")
    with ExitStack() as stack:
        pdfs = [
            stack.enter_context(_open(_read(Path(path), request.limits.file_size_bytes)))
            for path in request.input_paths
        ]
        for (output_index, page_number, occurrence), record in zip(expected, records, strict=True):
            if not 0 <= output_index < len(pdfs):
                raise output_invalid("deskew_provenance")
            page = pdfs[output_index].pages[page_number - 1]
            streams = content_streams(page)
            if len(streams) < 3:
                raise output_invalid("deskew_provenance")
            scale = occurrence.deskew_scale if scaled else 1.0
            if (
                isinstance(record, DeskewRecordV6) != scaled
                or (scaled and record.scale != scale)
                or record.degrees != occurrence.deskew_degrees
                or sha256(streams[0].read_bytes()) != record.prefix_sha256
                or streams[-1].read_bytes() != deskew.SUFFIX
                or sha256(deskew.SUFFIX) != record.suffix_sha256
                or deskew.deskew_matrix(record.degrees, crop_box(page), scale)
                != tuple(record.matrix)
                or deskew.prefix_stream(record.matrix) != streams[0].read_bytes()
            ):
                raise output_invalid("deskew_provenance")
    return EngineVersions(pikepdf=pikepdf.__version__, qpdf=pikepdf.__libqpdf_version__)


def _verify_page(
    item,
    source_pdf,
    source_document,
    derivative_pdf,
    derivative_document,
    budget,
    expected_page,
    source_annotated=False,
) -> None:
    source_page = source_pdf.pages[item.source.page_number - 1]
    if source_annotated or _has_annotations(source_page.obj):
        raise output_invalid("deskew_annotations")
    derivative_page = derivative_pdf.pages[item.occurrence.output_page_number - 1]
    expected_prefix = deskew.prefix_stream(
        deskew.deskew_matrix(item.deskew_degrees, crop_box(source_page), item.deskew_scale)
    )
    contents = content_streams(derivative_page)
    originals = content_streams(source_page)
    if len(contents) != len(originals) + 2:
        raise output_invalid("deskew_wrapper")
    prefix_bytes = contents[0].read_bytes()
    if prefix_bytes != expected_prefix or contents[-1].read_bytes() != deskew.SUFFIX:
        raise output_invalid("deskew_wrapper")
    if any(
        content.read_bytes() != original.read_bytes()
        for content, original in zip(contents[1:-1], originals, strict=True)
    ):
        raise output_invalid("deskew_wrapper")
    # The streams between P and S, with the MediaBox, must hash to the source page digest.
    digest = hashlib.sha256()
    for content in contents[1:-1]:
        digest.update(content.read_bytes())
    digest.update(canonical_json([float(value) for value in derivative_page.mediabox]))
    if digest.hexdigest() != page_digest(source_page):
        raise output_invalid("deskew_wrapper")
    # Everything else that determines the rendered page must match the source page:
    # all boxes, /Rotate, the resources graph (image XObjects), and annotations.
    check_page_bound(expected_page, derivative_page, source_page)
    matrix = deskew.deskew_matrix(item.deskew_degrees, crop_box(source_page), item.deskew_scale)
    source_image, source_geometry = render_page(
        source_document,
        item.source.page_number,
        deskew.VERIFY_DPI,
        budget,
        boxes=page_boxes(source_page),
        color=True,
    )
    derivative_image, derivative_geometry = render_page(
        derivative_document,
        item.occurrence.output_page_number,
        deskew.VERIFY_DPI,
        budget,
        boxes=page_boxes(derivative_page),
        color=True,
    )
    source_mask, _ = foreground(source_image)
    derivative_mask, _ = foreground(derivative_image)
    visible = _visible_bounds(derivative_page)
    if not mapped_foreground_ok(
        source_mask,
        source_geometry,
        derivative_mask,
        derivative_geometry,
        matrix,
        visible,
    ):
        raise output_invalid("deskew_foreground")
    _check_foreground_inside_crop(derivative_mask, derivative_geometry, visible)
