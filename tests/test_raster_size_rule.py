"""The raster size rule computes the bitmap size pypdfium2 renders (#216).

PDFium holds a page's size in single precision: each side is the ``float`` difference of the
single-precision coordinates of the CropBox intersected with the MediaBox, swapped for /Rotate
90 and 270. pypdfium2 sizes its bitmap as ``ceil(side * dpi / 72)``. The double-precision
difference of the same coordinates can scale to the other side of an integer, so the rule of
0.1.0a24 was one pixel off for some boxes and ``render_page`` refused them with
``raster_size``. A box that starts at 0 is never affected: both differences are the end
coordinate itself, so each affected page here has a twin at the origin with the same
single-precision size, which rendered before the fix as well.
"""

import io
import json
import math
import os
import random
import struct

import pikepdf
import pypdfium2 as pdfium
import pytest
from PIL import Image

from iceshelf_capture.batch_compose import create_batch_plan, parse_layout
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.blank_pages import measure_ink
from iceshelf_capture.errors import IsolationError
from iceshelf_capture.geometry import expected_size
from iceshelf_capture.limits import MAX_PAGE_PIXELS, MAX_SIDE_PX
from iceshelf_capture.models import SourcePage
from iceshelf_capture.models_recognition import CodeRules, RecognitionProfile
from iceshelf_capture.native_raster import (
    RasterBudget,
    render_page,
    resolve_boxes,
    visible_crop_box,
)
from iceshelf_capture.page_images import render_page_image
from iceshelf_capture.recognition import _estimated_pixels, recognize_pdf

# Strict isolation by default; ICESHELF_CAPTURE_TEST_ISOLATION=limits-only is an explicit local
# override for hosts without bubblewrap/user namespaces.
ISOLATION = os.environ.get("ICESHELF_CAPTURE_TEST_ISOLATION") or "strict"
DPIS = (72.0, 100.0, 150.0, 200.0, 300.0)
# The reproducer of #216 at the ink DPI: PDFium renders 582 pixels, the double rule said 581.
REPRODUCER = (10.55, 0, 428.87, 842)
REPRODUCER_TWIN = (0, 0, 418.32, 842)
INK_DPI = 100.0
DESKEW_DPI = 150.0  # deskew.CHECK_DPI and deskew.VERIFY_DPI
# (box, dpi): boxes whose double difference scales to the other side of an integer, so the
# double rule is one pixel off. #216's examples at the ink DPI, and two pages at the deskew
# DPI, in both directions (PDFium's raster one pixel wider, and one pixel narrower).
DISCRIMINATING = (
    (REPRODUCER, 100.0),
    ((51.52, 0, 749.2, 842), 100.0),
    ((10.52, 0, 395.0, 480), 150.0),
    ((10.01, 0, 394.01, 480), 150.0),
)
GRAY_BAR = b"0.2 g 60 300 200 40 re f\n"


def single(value: float) -> float:
    (rounded,) = struct.unpack("f", struct.pack("f", value))
    return rounded


def double_rule(box, rotation, dpi):
    """The rule of 0.1.0a24: the double difference of the single-precision coordinates."""
    scale = dpi / 72.0
    x0, y0, x1, y1 = (single(value) for value in box)
    width = math.ceil((x1 - x0) * scale)
    height = math.ceil((y1 - y0) * scale)
    return (height, width) if rotation in (90, 270) else (width, height)


def number(value):
    return float(value) if isinstance(value, float) else int(value)


def pdf_bytes(boxes, *, rotation=0, content=b"") -> bytes:
    """One page per MediaBox, each with ``content`` and the given /Rotate."""
    pdf = pikepdf.new()
    for box in boxes:
        page = pikepdf.Dictionary(
            Type=pikepdf.Name.Page, MediaBox=pikepdf.Array([number(v) for v in box])
        )
        page.Contents = pdf.make_stream(content)
        if rotation:
            page.Rotate = rotation
        pdf.pages.append(pikepdf.Page(page))
    buffer = io.BytesIO()
    pdf.save(buffer)
    return buffer.getvalue()


def pdfium_size(box, dpi):
    """The size of the bitmap pypdfium2 renders for a page with this MediaBox."""
    with pdfium.PdfDocument(pdf_bytes([box])) as document:
        page = document[0]
        bitmap = page.render(scale=dpi / 72.0, grayscale=True)
        size = (bitmap.width, bitmap.height)
        page.close()
    return size


def measured_boxes():
    """The 400 random MediaBoxes of #216's measurement (seed 209)."""
    rng = random.Random(209)
    boxes = []
    for _ in range(400):
        digits = rng.choice([0, 1, 2, 3, 4, 5])
        x0 = round(rng.uniform(-500, 500), digits)
        y0 = round(rng.uniform(-500, 500), digits)
        width = round(rng.uniform(1, 2000), digits)
        height = round(rng.uniform(1, 2000), digits)
        boxes.append([x0, y0, round(x0 + width, digits), round(y0 + height, digits)])
    return boxes


def test_measured_pairs_render_to_the_computed_geometry():
    """All 2000 box and DPI pairs of the measurement: the raster is the computed geometry."""
    media_boxes = measured_boxes()
    data = pdf_bytes(media_boxes)
    resolved = resolve_boxes(data, range(1, len(media_boxes) + 1))
    widths = heights = over_limit = 0
    with pdfium.PdfDocument(data) as document:
        for page_number, boxes in resolved.items():
            visible = visible_crop_box(*boxes)
            for dpi in DPIS:
                size = expected_size(visible, 0, dpi)
                before = double_rule(visible, 0, dpi)
                widths += before[0] != size[0]
                heights += before[1] != size[1]
                if max(size) > MAX_SIDE_PX or size[0] * size[1] > MAX_PAGE_PIXELS:
                    with pytest.raises(IsolationError) as caught:
                        render_page(document, page_number, dpi, RasterBudget(), boxes=boxes)
                    assert caught.value.code == "RESOURCE_LIMIT"
                    over_limit += 1
                    continue
                image, geometry = render_page(
                    document, page_number, dpi, RasterBudget(), boxes=boxes
                )
                assert image.size == (geometry.width_px, geometry.height_px) == size
    # The sample discriminates: the double rule was off in 9 widths and 5 heights (#216).
    assert (widths, heights, over_limit) == (9, 5, 18)


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
@pytest.mark.parametrize(("box", "dpi"), DISCRIMINATING)
def test_sizing_is_pinned_to_pdfium_and_pypdfium2(box, dpi, rotation):
    """Fails when PDFium's page size or pypdfium2's bitmap sizing changes its arithmetic."""
    data = pdf_bytes([box], rotation=rotation, content=GRAY_BAR)
    boxes = resolve_boxes(data, (1,))[1]
    x0, y0, x1, y1 = boxes[0]
    sides = (single(x1 - x0), single(y1 - y0))
    displayed = sides[::-1] if rotation in (90, 270) else sides
    scale = dpi / 72.0
    with pdfium.PdfDocument(data) as document:
        page = document[0]
        # PDFium: the page size is the single-precision difference, swapped by /Rotate.
        assert (page.get_width(), page.get_height()) == displayed
        # pypdfium2: each bitmap side is ceil(page size * scale), a double product.
        bitmap = page.render(scale=scale, grayscale=True)
        rendered = (bitmap.width, bitmap.height)
        assert rendered == tuple(math.ceil(side * scale) for side in displayed)
        page.close()
        assert expected_size(boxes[0], rotation, dpi) == rendered
        # The box discriminates: the double-precision difference gives another size.
        assert double_rule(boxes[0], rotation, dpi) != rendered
        image, geometry = render_page(document, 1, dpi, RasterBudget(), boxes=boxes)
    assert image.size == (geometry.width_px, geometry.height_px) == rendered


@pytest.mark.parametrize(("side", "delta"), [(2, 1.0), (2, -0.5), (3, 0.5), (3, -0.5)])
def test_one_pixel_beyond_the_rounding_is_refused(side, delta):
    """``raster_size`` stays exact: geometry one pixel off PDFium's raster fails closed."""
    data = pdf_bytes([REPRODUCER], content=GRAY_BAR)
    media, _ = resolve_boxes(data, (1,))[1]
    changed = tuple(single(v + delta) if i == side else v for i, v in enumerate(media))
    rendered = pdfium_size(REPRODUCER, INK_DPI)
    computed = expected_size(changed, 0, INK_DPI)
    assert sorted(abs(a - b) for a, b in zip(computed, rendered, strict=True)) == [0, 1]
    with pdfium.PdfDocument(data) as document:
        with pytest.raises(IsolationError) as caught:
            render_page(document, 1, INK_DPI, RasterBudget(), boxes=(changed, changed))
    assert caught.value.code == "OUTPUT_INVALID"
    assert caught.value.context == {"check": "raster_size"}


def without_identity(record):
    """A result's fields without the source hash and page ids, which differ between twins."""
    return {
        key: value
        for key, value in record.model_dump(mode="json").items()
        if key not in ("source_sha256", "source_page_id")
    }


def write_twins(tmp_path):
    """The reproducer page and its twin at the origin, which draws the bar at the same place.

    The twin moves its content by the reproducer's origin, so the bar keeps its position
    relative to the visible region.
    """
    origin = f"q 1 0 0 1 {-REPRODUCER[0]:g} {-REPRODUCER[1]:g} cm ".encode("ascii")
    paths = []
    for name, box, content in (
        ("fails", REPRODUCER, GRAY_BAR),
        ("twin", REPRODUCER_TWIN, origin + GRAY_BAR + b"Q\n"),
    ):
        path = tmp_path / f"{name}.pdf"
        path.write_bytes(pdf_bytes([box], content=content))
        paths.append(path)
    return paths


def test_reproducer_measures_ink_like_its_twin(tmp_path):
    fails, twin = write_twins(tmp_path)
    assert double_rule(REPRODUCER, 0, INK_DPI) == (581, 1170)
    rendered = pdfium_size(REPRODUCER, INK_DPI)
    assert double_rule(REPRODUCER_TWIN, 0, INK_DPI) == pdfium_size(REPRODUCER_TWIN, INK_DPI)
    assert rendered == pdfium_size(REPRODUCER_TWIN, INK_DPI) == (582, 1170)
    found, expected = (measure_ink(path, isolation=ISOLATION) for path in (fails, twin))
    assert [without_identity(page) for page in found.pages] == [
        without_identity(page) for page in expected.pages
    ]
    assert found.pages[0].ink_share > 0


def test_reproducer_page_image_has_pdfium_raster_size(tmp_path):
    """The worker renders it, and the parent's own size check computes the same size."""
    fails, twin = write_twins(tmp_path)
    found, expected = (
        render_page_image(path, 1, dpi=INK_DPI, longest_edge=2000, isolation=ISOLATION)
        for path in (fails, twin)
    )
    assert (found.geometry.width_px, found.geometry.height_px) == (582, 1170)
    assert (found.width_px, found.height_px) == (expected.width_px, expected.height_px)
    assert found.png_sha256 == expected.png_sha256


def test_reproducer_is_recognized_at_the_profile_dpi(tmp_path):
    fails, twin = write_twins(tmp_path)
    profile = RecognitionProfile(
        name="codes", revision=1, dpi=INK_DPI, codes=CodeRules(symbologies=("QRCode",))
    )
    found, expected = (recognize_pdf(path, profile, isolation=ISOLATION) for path in (fails, twin))
    assert found.pages == expected.pages
    assert found.observations == expected.observations == ()


def scan_pdf(path, box):
    """A scanned page: one image over the box, a dark block, and ink at a corner."""
    width, height = round(box[2] - box[0], 2), round(box[3] - box[1], 2)
    size = (round(width * DESKEW_DPI / 72), round(height * DESKEW_DPI / 72))
    image = Image.new("L", size, 235)
    image.paste(0, (size[0] // 2 - 80, size[1] // 2 - 80, size[0] // 2 + 80, size[1] // 2 + 80))
    image.paste(90, (0, size[1] - 40, 40, size[1]))
    with pikepdf.new() as pdf:
        stream = pikepdf.Stream(pdf, image.tobytes())
        stream.Type, stream.Subtype = pikepdf.Name.XObject, pikepdf.Name.Image
        stream.Width, stream.Height = image.size
        stream.ColorSpace, stream.BitsPerComponent = pikepdf.Name.DeviceGray, 8
        program = f"q {width:g} 0 0 {height:g} {box[0]:g} {box[1]:g} cm /Scan Do Q"
        page = pikepdf.Dictionary(
            Type=pikepdf.Name.Page,
            MediaBox=pikepdf.Array([number(v) for v in box]),
            Contents=pdf.make_stream(program.encode("ascii")),
            Resources=pikepdf.Dictionary(
                XObject=pikepdf.Dictionary(Scan=pdf.make_indirect(stream))
            ),
        )
        pdf.pages.append(pikepdf.Page(page))
        pdf.save(path)
    return path


def deskewed(tmp_path, path):
    """Compose with an explicit 1-degree deskew, then Apply, which verifies the output."""
    document = {"schema_version": "layout/2", "outputs": [{"pages": ["1:1~1.00"]}]}
    plan = create_batch_plan(
        [path], parse_layout(json.dumps(document).encode()), isolation=ISOLATION
    )
    out = tmp_path / f"run-{path.stem}"
    manifest = apply_batch_plan(plan, [path], out, isolation=ISOLATION)
    output = (out / manifest.outputs[0].file_name).read_bytes()
    return plan.outputs[0].pages[0], manifest.outputs[0].pages[0].deskew, output


@pytest.mark.parametrize("box", [box for box, dpi in DISCRIMINATING if dpi == DESKEW_DPI])
def test_deskew_plan_and_apply_match_a_twin_without_the_difference(tmp_path, box):
    """Page class, fit, and Apply verification render at 150 DPI; the twin is at the origin."""
    twin_box = (0, 0, round(box[2] - box[0], 2), box[3])
    rendered = pdfium_size(box, DESKEW_DPI)
    assert double_rule(box, 0, DESKEW_DPI) != rendered
    assert double_rule(twin_box, 0, DESKEW_DPI) == pdfium_size(twin_box, DESKEW_DPI) == rendered
    affected = scan_pdf(tmp_path / "affected.pdf", box)
    twin = scan_pdf(tmp_path / "twin.pdf", twin_box)
    (page, record, output), (twin_page, twin_record, twin_output) = (
        deskewed(tmp_path, path) for path in (affected, twin)
    )
    assert page.deskew_degrees == twin_page.deskew_degrees == 1.0
    # The corner ink makes the fit shrink the page, from ink points the render located.
    assert page.deskew_scale == twin_page.deskew_scale < 1.0
    assert record.degrees == twin_record.degrees
    assert record.scale == twin_record.scale
    assert record.matrix[:4] == twin_record.matrix[:4]
    images = []
    for data, page_box in ((output, box), (twin_output, twin_box)):
        resolved = resolve_boxes(data, (1,))[1]
        with pdfium.PdfDocument(data) as document:
            image, geometry = render_page(
                document, 1, DESKEW_DPI, RasterBudget(), boxes=resolved, color=True
            )
        assert geometry.crop_box == tuple(single(v) for v in page_box)
        images.append(image)
    assert images[0].size == images[1].size == rendered
    assert images[0].tobytes() == images[1].tobytes()


def test_job_estimate_counts_the_pixels_pdfium_renders():
    """The parent plans job budgets with the same rule, so the estimate is not one short."""
    page = SourcePage(page_id="p1", page_number=1, media_box=REPRODUCER, rotation_clockwise=0)
    assert _estimated_pixels(page, INK_DPI) == 582 * 1170
    inverted = page.model_copy(update={"media_box": (428.87, 842, 10.55, 0)})
    assert _estimated_pixels(inverted, INK_DPI) == 582 * 1170
