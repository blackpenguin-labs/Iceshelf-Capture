"""Deskew verification of a visible CropBox at every /Rotate value (#19).

The mapped-foreground gate samples each source foreground pixel at its center. The
pixel corner lies on the pixel boundary, so the small negative displacement of a
rotated mapping truncated into the neighboring pixel (a mean half-pixel bias); on top
of PDFium's own offset for matrix-rotated image XObjects (about +1.6 px at /Rotate 180
at 150 DPI) that exhausted the VERIFY_NEIGHBORHOOD_PX budget for ``/Rotate 180`` with
an inside CropBox (41 of 4032 required pixels missed against the 1% budget). The
thresholds were unchanged then; since #207 the neighborhood also covers PDFium's
page-size-dependent placement error (``deskew.verify_neighborhood_px``).
``mapped_foreground_ok`` is controlled directly below with the real render/mask/matrix
pipeline of ``native_deskew._verify_page``; the worker-level whitened-image test only
covers structural tampering (the resources check).
"""

import io
import os
from hashlib import sha256

import pikepdf
import pypdfium2 as pdfium
import pytest
from PIL import Image
from test_deskew_visible_crop import cropped_scan, layout

from iceshelf_capture import deskew, limits
from iceshelf_capture.batch_compose import create_batch_plan
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.errors import IsolationError
from iceshelf_capture.geometry import RasterGeometry
from iceshelf_capture.models_batch import CompletionV2, ManifestV4
from iceshelf_capture.native_deskew import _visible_bounds, foreground, mapped_foreground_ok
from iceshelf_capture.native_ops import crop_box
from iceshelf_capture.native_raster import RasterBudget, render_page, resolve_boxes
from iceshelf_capture.worker_protocol import WorkerRequest
from iceshelf_capture.worker_runner import run_worker, staged_batch_job

# Strict isolation by default; ICESHELF_CAPTURE_TEST_ISOLATION=limits-only is an explicit local
# override for hosts without bubblewrap/user namespaces.
ISOLATION = os.environ.get("ICESHELF_CAPTURE_TEST_ISOLATION") or "strict"
RENDER_SCALE = 150 / 72
# Ink-preservation tolerances for the independent PDFium render (measured over the
# twelve cases: ink count within 1.5% of the source, every bbox edge within 3 px).
INK_COUNT_TOLERANCE = 0.05
BBOX_TOLERANCE_PX = 4
CROPS = [(20, 30, 180, 270), (-20, -30, 220, 330), (20, 30, 220, 330)]
CROP_IDS = ["inside", "outside", "partial"]


def render_ink(data):
    """(ink pixel count, ink bounding box, size) of a page rendered by PDFium at 150 DPI."""
    document = pdfium.PdfDocument(data)
    try:
        image = document[0].render(scale=RENDER_SCALE, grayscale=True).to_pil().convert("L")
    finally:
        document.close()
    ink = image.point(lambda value: 255 if value < 128 else 0)
    return ink.histogram()[255], ink.getbbox(), image.size


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
@pytest.mark.parametrize("crop", CROPS, ids=CROP_IDS)
def test_visible_crop_deskew_at_every_rotation(tmp_path, rotation, crop):
    source = cropped_scan(tmp_path / "source.pdf", crop, rotation)
    before = source.read_bytes()
    plan = create_batch_plan([source], layout("layout/2", "1:1~1.00"), isolation=ISOLATION)
    out = tmp_path / "out"
    manifest = apply_batch_plan(plan, [source], out, isolation=ISOLATION)

    assert source.read_bytes() == before
    result = out / "result-1.pdf"
    assert ManifestV4.model_validate_json((out / "manifest.json").read_bytes()) == manifest
    receipt = CompletionV2.model_validate_json((out / "COMPLETE").read_bytes())
    assert receipt.plan_digest == manifest.plan_digest == plan.plan_digest
    assert receipt.manifest_sha256 == sha256((out / "manifest.json").read_bytes()).hexdigest()
    (completed,), (published,) = receipt.outputs, manifest.outputs
    assert completed.file_name == published.file_name == result.name
    assert completed.sha256 == published.sha256 == sha256(result.read_bytes()).hexdigest()
    assert manifest.outputs[0].pages[0].deskew.degrees == 1.0
    with pikepdf.open(result) as derivative:
        assert len(derivative.pages) == 1
        assert int(derivative.pages[0].obj.get("/Rotate", 0)) == rotation

    # Independent evidence that the visible ink is preserved, not only the page count.
    count, box, size = render_ink(before)
    out_count, out_box, out_size = render_ink(result.read_bytes())
    assert count > 3000 and out_size == size
    assert abs(out_count - count) <= INK_COUNT_TOLERANCE * count
    assert all(abs(a - b) <= BBOX_TOLERANCE_PX for a, b in zip(box, out_box, strict=True))


def test_mapped_foreground_samples_pixel_centers():
    """A sub-pixel mapped displacement must not push an edge pixel out of the budget.

    At /Rotate 180 the derivative ink sits 2 px right/down of the source (the renderer
    offset) and the matrix moves positions 0.3 px up/left. From the pixel centers every
    source pixel lands within the 2 px neighborhood; from the corners the leading
    column and row would land one pixel further away and miss.
    """
    geometry = RasterGeometry(
        media_box=(0.0, 0.0, 100.0, 100.0),
        crop_box=(0.0, 0.0, 100.0, 100.0),
        rotation_clockwise=180,
        dpi=72.0,
        width_px=100,
        height_px=100,
    )
    bounds = (0.0, 0.0, 100.0, 100.0)
    matrix = (1.0, 0.0, 0.0, 1.0, 0.3, -0.3)  # display shift (-0.3, -0.3) at /Rotate 180
    source = Image.new("L", (100, 100), 0)
    source.paste(255, (40, 40, 60, 60))
    shifted = Image.new("L", (100, 100), 0)
    shifted.paste(255, (42, 42, 62, 62))
    assert mapped_foreground_ok(source, geometry, shifted, geometry, matrix, bounds)
    # The same displacement beyond the neighborhood budget still fails closed.
    far = Image.new("L", (100, 100), 0)
    far.paste(255, (44, 44, 64, 64))
    assert not mapped_foreground_ok(source, geometry, far, geometry, matrix, bounds)


def whiten_scan(data):
    """The output PDF with the right third of the scanned 30 px block whitened (a hole)."""
    with pikepdf.open(io.BytesIO(data)) as pdf:
        xobject = pdf.pages[0].obj.Resources.XObject.Scan
        raster = Image.open(io.BytesIO(xobject.read_raw_bytes())).convert("L")
        cx, cy = raster.width // 2, raster.height // 2
        raster.paste(255, (cx + 5, cy - 15, cx + 15, cy + 15))
        buffer = io.BytesIO()
        raster.save(buffer, "JPEG", quality=92)
        xobject.write(buffer.getvalue(), filter=pikepdf.Name.DCTDecode)
        out = io.BytesIO()
        pdf.save(out)
    return out.getvalue()


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_visible_crop_deskew_rejects_tampered_image_resource(tmp_path, rotation):
    """Structural tamper control: a changed image XObject in a valid output is rejected.

    ``whiten_scan`` rewrites the image bytes, so ``_verify_page`` rejects the derivative
    in ``check_page_bound`` (resources graph) before any rendering. This does NOT
    exercise the raster gate; see ``test_mapped_foreground_gate_*`` below for that.
    """
    crop = (20, 30, 180, 270)
    source = cropped_scan(tmp_path / "source.pdf", crop, rotation)
    plan = create_batch_plan([source], layout("layout/2", "1:1~1.00"), isolation=ISOLATION)
    out = tmp_path / "out"
    apply_batch_plan(plan, [source], out, isolation=ISOLATION)
    good = (out / "result-1.pdf").read_bytes()
    broken = whiten_scan(good)
    # The fixture really loses about a third of the ink while keeping the rest.
    assert 0.5 * render_ink(good)[0] < render_ink(broken)[0] < 0.8 * render_ink(good)[0]
    mode = ISOLATION
    with staged_batch_job((source.read_bytes(), broken), 0) as (paths, _):
        request = WorkerRequest(
            operation="deskew_verify",
            input_path=str(paths[0]),
            input_paths=tuple(map(str, paths)),
            batch_plan=plan,
            mode=mode,
        )
        with pytest.raises(IsolationError, match="OUTPUT_INVALID"):
            run_worker(request, mode=mode, limits=limits.DEFAULT_LIMITS)


HOLE_CROP = (20, 30, 180, 270)


def rendered_pair(tmp_path, rotation):
    """Source and valid derivative rendered exactly as ``native_deskew._verify_page`` does.

    Returns (source_mask, source_geometry, derivative_mask, derivative_geometry, matrix,
    visible bounds, derivative bytes). The inside-CropBox case plans without a fit scale.
    """
    source = cropped_scan(tmp_path / "source.pdf", HOLE_CROP, rotation)
    plan = create_batch_plan([source], layout("layout/2", "1:1~1.00"), isolation=ISOLATION)
    out = tmp_path / "out"
    apply_batch_plan(plan, [source], out, isolation=ISOLATION)
    derivative_bytes = (out / "result-1.pdf").read_bytes()
    return (*render_masks(source.read_bytes(), derivative_bytes), derivative_bytes)


def render_masks(source_bytes, derivative_bytes):
    with pikepdf.open(io.BytesIO(source_bytes)) as pdf:
        matrix = deskew.deskew_matrix(1.0, crop_box(pdf.pages[0]), 1.0)
    with pikepdf.open(io.BytesIO(derivative_bytes)) as pdf:
        visible = _visible_bounds(pdf.pages[0])
    budget = RasterBudget()
    documents = [pdfium.PdfDocument(data) for data in (source_bytes, derivative_bytes)]
    try:
        masks = []
        for document, data in zip(documents, (source_bytes, derivative_bytes), strict=True):
            boxes = resolve_boxes(data, (1,))[1]
            image, geometry = render_page(
                document, 1, deskew.VERIFY_DPI, budget, boxes=boxes, color=True
            )
            masks.append((foreground(image)[0], geometry))
    finally:
        for document in documents:
            document.close()
    (source_mask, source_geometry), (derivative_mask, derivative_geometry) = masks
    return source_mask, source_geometry, derivative_mask, derivative_geometry, matrix, visible


def gate(rendered, derivative_mask=None):
    source_mask, source_geometry, mask, geometry, matrix, visible = rendered[:6]
    return mapped_foreground_ok(
        source_mask,
        source_geometry,
        mask if derivative_mask is None else derivative_mask,
        geometry,
        matrix,
        visible,
    )


def clear_right_third(mask):
    """A block-sized hole: the right third of the derivative foreground's width."""
    left, top, right, bottom = mask.getbbox()
    out = mask.copy()
    out.paste(0, (right - (right - left) // 3, top, right, bottom))
    return out


def shifted(mask, dx):
    out = Image.new("L", mask.size, 0)
    out.paste(mask, (dx, 0))
    return out


# NOTE: the neighborhood (4 px on these small pages, ``deskew.verify_neighborhood_px``)
# inherently tolerates holes up to about twice its radius (every source pixel finds
# derivative foreground within it); documented in native_deskew_mapping. The holes below
# are ~20 px wide.
@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_mapped_foreground_gate_controls(tmp_path, rotation):
    """Positive and negative controls of ``mapped_foreground_ok`` on real renders."""
    rendered = rendered_pair(tmp_path, rotation)
    derivative_mask = rendered[2]
    assert gate(rendered)  # positive control: the valid derivative passes

    # Negative control 1: a block-sized hole (a third of the block) in the derivative mask.
    holed = clear_right_third(derivative_mask)
    assert holed.histogram()[255] < 0.8 * derivative_mask.histogram()[255]
    assert not gate(rendered, holed)

    # Negative control 2: the whitened image rendered for real, mask taken from the render.
    whitened = whiten_scan(rendered[6])
    rendered_whitened = render_masks((tmp_path / "source.pdf").read_bytes(), whitened)
    assert not gate(rendered, rendered_whitened[2])

    # Negative control 3: a mask displaced beyond the neighborhood budget.
    far = 2 * deskew.verify_neighborhood_px(*derivative_mask.size, rendered[4]) + 6
    assert not gate(rendered, shifted(derivative_mask, far))
