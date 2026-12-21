"""Deskew verification of full-page raster scans against PDFium's image placement (#207).

A duplex eSCL stack (A4, grayscale, 300 dpi) failed the isolated Apply with
``OUTPUT_INVALID`` (check ``deskew_foreground``) although compose had accepted the plan
and no ink was lost. PDFium draws a matrix-rotated image by sampling every device pixel
through a device-to-image matrix whose coefficients it rounds to multiples of 1/256
(``CFX_BilinearMatrix`` in ``core/fxge/dib/cfx_imagetransformer.cpp``), so the rendered
ink drifts from its mathematical position by up to about (width + height) / 512 device
pixels, growing across the page. A full A4 page at 150 DPI drifted up to 5.5 px at
deskew angles up to 2 degrees, beyond the former fixed 2 px neighborhood; vector content
does not drift. The scan below is synthetic: thin random strokes over the whole page,
deterministic, without fonts or random noise.
"""

import io
import json
import math
import os
import random
from hashlib import sha256

import pikepdf
import pypdfium2 as pdfium
import pytest
from PIL import Image, ImageDraw, ImageFilter

from iceshelf_capture import deskew
from iceshelf_capture.batch_compose import create_batch_plan, parse_layout
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.models_batch import CompletionV2, ManifestV4
from iceshelf_capture.native_deskew import foreground, mapped_foreground_ok
from iceshelf_capture.native_raster import RasterBudget, render_page, resolve_boxes

ISOLATION = os.environ.get("ICESHELF_CAPTURE_TEST_ISOLATION") or "strict"
PAGE = (595.2, 841.92)  # A4 as the eSCL scanner writes it
SCAN_PX = (2480, 3508)  # A4 at 300 dpi
BOUNDS = (0.0, 0.0, *PAGE)
PAPER, INK = 238, 25


def stroke_scan(seed=207):
    """A grayscale full-page 'text' scan: lines of words made of thin vertical strokes."""
    rng = random.Random(seed)
    image = Image.new("L", SCAN_PX, PAPER)
    draw = ImageDraw.Draw(image)
    for top in range(260, SCAN_PX[1] - 300, 88):
        x = 230
        while x < SCAN_PX[0] - 260:
            word_end = min(x + rng.randint(80, 260), SCAN_PX[0] - 230)
            while x < word_end:
                width, height = rng.randint(4, 6), rng.randint(28, 42)
                draw.rectangle((x, top + 42 - height, x + width - 1, top + 41), fill=INK)
                if rng.random() < 0.3:
                    draw.rectangle((x, top + 20, x + rng.randint(10, 18), top + 24), fill=INK)
                x += width + rng.randint(7, 16)
            x += rng.randint(25, 40)
    return image.filter(ImageFilter.GaussianBlur(0.6))


@pytest.fixture(scope="module")
def scan():
    return stroke_scan()


def scan_page(pdf, image, matrix=None, rotation=0):
    """One scanner page drawing ``image`` over the page, deskew-wrapped when ``matrix``."""
    xobject = pikepdf.Stream(pdf, image.tobytes())  # pikepdf compresses it with Flate
    xobject.Type, xobject.Subtype = pikepdf.Name.XObject, pikepdf.Name.Image
    xobject.Width, xobject.Height = image.size
    xobject.ColorSpace, xobject.BitsPerComponent = pikepdf.Name.DeviceGray, 8
    streams = [pdf.make_stream(f"q {PAGE[0]} 0 0 {PAGE[1]} 0 0 cm /Im0 Do Q\n".encode())]
    if matrix is not None:
        prefix = pdf.make_stream(deskew.prefix_stream(matrix))
        streams = [prefix, *streams, pdf.make_stream(deskew.SUFFIX)]
    page = pikepdf.Dictionary(
        Type=pikepdf.Name.Page,
        MediaBox=pikepdf.Array([0, 0, *PAGE]),
        Resources=pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im0=pdf.make_indirect(xobject))),
        Contents=pikepdf.Array(streams),
    )
    if rotation:
        page.Rotate = rotation
    pdf.pages.append(pikepdf.Page(page))


def page_bytes(image, matrix=None, rotation=0):
    with pikepdf.new() as pdf:
        scan_page(pdf, image, matrix, rotation)
        out = io.BytesIO()
        pdf.save(out)
    return out.getvalue()


def mask(data):
    document = pdfium.PdfDocument(data)
    try:
        image, geometry = render_page(
            document,
            1,
            deskew.VERIFY_DPI,
            RasterBudget(),
            boxes=resolve_boxes(data, (1,))[1],
            color=True,
        )
    finally:
        document.close()
    return foreground(image)[0], geometry


def rendered(scan, degrees, rotation, derivative_scan=None, *, scale=1.0):
    """Source and derivative masks as ``native_deskew._verify_page`` renders them."""
    matrix = deskew.deskew_matrix(degrees, BOUNDS, scale)
    source_mask, source_geometry = mask(page_bytes(scan))
    derivative = page_bytes(derivative_scan or scan, matrix, rotation)
    derivative_mask, derivative_geometry = mask(derivative)
    return source_mask, source_geometry, derivative_mask, derivative_geometry, matrix


def gate(pair, derivative_mask=None):
    source_mask, source_geometry, mask_, geometry, matrix = pair
    chosen = mask_ if derivative_mask is None else derivative_mask
    return mapped_foreground_ok(source_mask, source_geometry, chosen, geometry, matrix, BOUNDS)


def test_the_neighborhood_covers_pdfium_image_placement():
    """VERIFY_NEIGHBORHOOD_PX plus the fixed-point bound (|cos| + |sin|)(w + h) / 512."""
    a4 = (1240, 1754)  # A4 at the fixed 150 DPI
    for degrees, expected in ((0.8, 8), (-1.7, 9), (10.0, 9)):
        matrix = deskew.deskew_matrix(degrees, BOUNDS)
        spread = abs(math.cos(math.radians(degrees))) + abs(math.sin(math.radians(degrees)))
        bound = math.ceil(spread * sum(a4) / 512)
        assert deskew.verify_neighborhood_px(*a4, matrix) == 2 + bound == expected
    # The fit scale does not change the bound; the page size does.
    scaled = deskew.deskew_matrix(0.8, BOUNDS, 0.98)
    assert deskew.verify_neighborhood_px(*a4, scaled) == 8
    assert deskew.verify_neighborhood_px(874, 1240, scaled) == 7  # A5
    assert deskew.verify_neighborhood_px(2480, 3508, scaled) == 14  # A2
    assert deskew.verify_neighborhood_px(10, 10, scaled) == deskew.VERIFY_NEIGHBORHOOD_PX + 1


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
@pytest.mark.parametrize("degrees", [0.8, -1.0])
def test_a_deskewed_full_page_scan_passes_the_gate(scan, degrees, rotation):
    """The angles that failed every /Rotate value with the former 2 px neighborhood."""
    assert gate(rendered(scan, degrees, rotation))


@pytest.mark.parametrize("scale", [0.95, 0.90])
def test_fitted_scan_keeps_the_same_verification_bound_and_detects_loss(scan, scale):
    pair = rendered(scan, 2.2, 180, scale=scale)
    assert deskew.verify_neighborhood_px(*pair[2].size, pair[4]) == 9
    assert gate(pair)
    whitened = scan.copy()
    whitened.paste(PAPER, (0, 1500, SCAN_PX[0], 1852))
    lost = rendered(scan, 2.2, 180, derivative_scan=whitened, scale=scale)[2]
    assert not gate(pair, lost)


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_the_wider_neighborhood_still_rejects_lost_and_displaced_ink(scan, rotation):
    pair = rendered(scan, 0.8, rotation)
    derivative_mask, geometry = pair[2], pair[3]
    radius = deskew.verify_neighborhood_px(geometry.width_px, geometry.height_px, pair[4])

    # Lost ink: four text lines whitened in the scan and rendered for real (about 10 %).
    whitened = scan.copy()
    whitened.paste(PAPER, (0, 1500, SCAN_PX[0], 1852))
    lost = rendered(scan, 0.8, rotation, derivative_scan=whitened)[2]
    assert lost.histogram()[255] < 0.93 * derivative_mask.histogram()[255]
    assert not gate(pair, lost)

    # Displaced ink: the whole derivative moved beyond the neighborhood, across the lines.
    moved = Image.new("L", derivative_mask.size, 0)
    moved.paste(derivative_mask, (0, 2 * radius + 6))
    assert not gate(pair, moved)


def duplex_layout():
    """Fronts deskewed in place, backs turned @180 and deskewed (the eSCL duplex case)."""
    pages = ["1:1~0.8", "1:2@180~-1.0", "1:3~-1.0", "1:4@180~0.8"]
    return parse_layout(
        json.dumps(
            {"schema_version": "layout/2", "outputs": [{"pages": pages}], "exclusions": []}
        ).encode()
    )


def test_a_deskewed_duplex_scan_stack_applies(tmp_path):
    """Compose and the isolated Apply complete for the four-page A4 duplex stack."""
    images = [stroke_scan(seed) for seed in (1, 2, 3, 4)]
    source = tmp_path / "scan.pdf"
    with pikepdf.new() as pdf:
        for image in images:
            scan_page(pdf, image)
        pdf.save(source)
    before = source.read_bytes()

    plan = create_batch_plan([source], duplex_layout(), isolation=ISOLATION)
    out = tmp_path / "out"
    manifest = apply_batch_plan(plan, [source], out, isolation=ISOLATION)

    assert source.read_bytes() == before
    assert ManifestV4.model_validate_json((out / "manifest.json").read_bytes()) == manifest
    receipt = CompletionV2.model_validate_json((out / "COMPLETE").read_bytes())
    assert receipt.plan_digest == manifest.plan_digest == plan.plan_digest
    (published,) = manifest.outputs
    assert published.sha256 == sha256((out / published.file_name).read_bytes()).hexdigest()
    assert [page.deskew.degrees for page in published.pages] == [0.8, -1.0, -1.0, 0.8]
    with pikepdf.open(out / published.file_name) as result:
        assert [int(page.obj.get("/Rotate", 0)) for page in result.pages] == [0, 180, 0, 180]
