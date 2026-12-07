"""Pages whose /MediaBox or /CropBox is inherited from the page tree (#209).

PDFium's page-level box getters read only the page dictionary and fall back to US Letter;
QPDF follows the page tree, as PDFium's renderer does. Every operation that rasterizes a page
takes its geometry from the QPDF-resolved boxes, so a page that inherits its boxes gives the
same result as its twin that carries the same boxes itself, in strict isolation.
"""

import json
import os

import pikepdf
import pypdfium2 as pdfium
import pytest
import zxingcpp
from pikepdf import Array, Dictionary, Name
from PIL import Image

from iceshelf_capture.batch_compose import create_batch_plan, parse_layout
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.blank_pages import measure_ink
from iceshelf_capture.errors import CaptureError, IsolationError
from iceshelf_capture.models_recognition import CodeRules, RecognitionProfile
from iceshelf_capture.page_images import render_page_image
from iceshelf_capture.recognition import recognize_pdf

# Strict isolation by default; ICESHELF_CAPTURE_TEST_ISOLATION=limits-only is an explicit local
# override for hosts without bubblewrap/user namespaces.
ISOLATION = os.environ.get("ICESHELF_CAPTURE_TEST_ISOLATION") or "strict"
# Neither box is US Letter or starts at the origin, so a Letter fallback changes both the
# raster size and the MediaBox origin that page points are measured from.
MEDIA = (10.0, 20.0, 210.0, 320.0)
CROP = (30.0, 50.0, 150.0, 250.0)
IMAGE_DPI = 150
# Where each box lives: on the page, on the /Pages node (inherited), or nowhere.
VARIANTS = {
    "inherited-media": ("tree", None),
    "inherited-crop": ("page", "tree"),
    "inherited-both": ("tree", "tree"),
    "inherited-media-own-crop": ("tree", "page"),
}
# The variants for which the Letter fallback misreads the visible region: the image covers
# that region, but less than half of what the page-level getters report.
MISREAD_REGION = ("inherited-media", "inherited-crop", "inherited-both")


def code_image(size):
    """A light scan of ``size`` pixels with one QR code well inside it."""
    barcode = zxingcpp.create_barcode("SPCAP:209", zxingcpp.BarcodeFormat.QRCode)
    pixels = memoryview(zxingcpp.write_barcode_to_image(barcode, scale=4))
    code = Image.frombytes("L", (pixels.shape[1], pixels.shape[0]), bytes(pixels))
    image = Image.new("L", size, 235)
    image.paste(code, ((size[0] - code.width) // 2, size[1] // 3))
    return image


def scan(path, media="page", crop=None):
    """A one-page scan whose image covers the visible region; boxes placed as requested."""
    visible = CROP if crop else MEDIA
    width, height = visible[2] - visible[0], visible[3] - visible[1]
    image = code_image((round(width * IMAGE_DPI / 72), round(height * IMAGE_DPI / 72)))
    with pikepdf.new() as pdf:
        stream = pikepdf.Stream(pdf, image.tobytes())
        stream.Type, stream.Subtype = Name.XObject, Name.Image
        stream.Width, stream.Height = image.size
        stream.ColorSpace, stream.BitsPerComponent = Name.DeviceGray, 8
        program = f"q {width:g} 0 0 {height:g} {visible[0]:g} {visible[1]:g} cm /Scan Do Q"
        page = Dictionary(
            Type=Name.Page,
            Contents=pdf.make_stream(program.encode("ascii")),
            Resources=Dictionary(XObject=Dictionary(Scan=pdf.make_indirect(stream))),
        )
        pdf.pages.append(pikepdf.Page(page))
        own, tree = pdf.pages[0].obj, pdf.Root.Pages
        for key, box, place in (("/MediaBox", MEDIA, media), ("/CropBox", CROP, crop)):
            if key in own:
                del own[key]
            if place is not None:
                (tree if place == "tree" else own)[key] = Array(box)
        pdf.save(path)
    # The file itself carries each box where requested; pikepdf would push inherited
    # attributes onto the page when it opens the file, so read the raw page tree.
    with pikepdf.open(path, inherit_page_attributes=False) as pdf:
        raw = pdf.Root.Pages.Kids[0]
        assert ("/MediaBox" in raw) == (media == "page")
        assert ("/CropBox" in raw) == (crop == "page")
    return path


def twins(tmp_path, variant):
    """The variant's page and its twin, which carries the same boxes on the page itself."""
    media, crop = VARIANTS[variant]
    inherited = scan(tmp_path / f"{variant}.pdf", media, crop)
    own = scan(tmp_path / "own.pdf", "page", "page" if crop else None)
    return inherited, own


def layout(reference):
    document = {"schema_version": "layout/2", "outputs": [{"pages": [reference]}]}
    return parse_layout(json.dumps(document).encode())


def without_identity(record):
    """A result's fields without the source hash and page ids, which differ between twins."""
    return {
        key: value
        for key, value in record.model_dump(mode="json").items()
        if key not in ("source_sha256", "source_page_id")
    }


@pytest.mark.parametrize("variant", VARIANTS)
def test_ink_matches_the_page_with_its_own_boxes(tmp_path, variant):
    inherited, own = twins(tmp_path, variant)
    found, expected = (measure_ink(path, isolation=ISOLATION) for path in (inherited, own))
    assert [without_identity(page) for page in found.pages] == [
        without_identity(page) for page in expected.pages
    ]


@pytest.mark.parametrize("variant", VARIANTS)
def test_page_image_matches_the_page_with_its_own_boxes(tmp_path, variant):
    inherited, own = twins(tmp_path, variant)
    found, expected = (
        render_page_image(path, 1, dpi=100, longest_edge=2000, isolation=ISOLATION)
        for path in (inherited, own)
    )
    assert found.geometry == expected.geometry
    assert found.geometry.media_box == MEDIA
    assert found.geometry.crop_box == (CROP if VARIANTS[variant][1] else MEDIA)
    assert (found.width_px, found.height_px) == (expected.width_px, expected.height_px)
    assert found.png_sha256 == expected.png_sha256


@pytest.mark.parametrize("variant", VARIANTS)
def test_recognition_locates_the_code_like_on_the_page_with_its_own_boxes(tmp_path, variant):
    inherited, own = twins(tmp_path, variant)
    profile = RecognitionProfile(
        name="codes", revision=1, dpi=300.0, codes=CodeRules(symbologies=("QRCode",))
    )
    found, expected = (
        recognize_pdf(path, profile, isolation=ISOLATION) for path in (inherited, own)
    )
    assert [o.value for o in expected.observations] == ["SPCAP:209"]
    assert [without_identity(o) for o in found.observations] == [
        without_identity(o) for o in expected.observations
    ]


@pytest.mark.parametrize("variant", VARIANTS)
def test_deskew_compose_and_apply_match_the_page_with_its_own_boxes(tmp_path, variant):
    """Compose classifies, renders and fits the page; Apply re-checks and verifies it."""
    inherited, own = twins(tmp_path, variant)
    before = inherited.read_bytes()
    results = []
    for path in (inherited, own):
        plan = create_batch_plan([path], layout("1:1~1.00"), isolation=ISOLATION)
        out = tmp_path / f"run-{path.stem}"
        manifest = apply_batch_plan(plan, [path], out, isolation=ISOLATION)
        output = out / manifest.outputs[0].file_name
        with pikepdf.open(output) as result, pikepdf.open(path) as source:
            boxes = [
                [[float(v) for v in getattr(page, key)] for key in ("mediabox", "cropbox")]
                for page in (result.pages[0], source.pages[0])
            ]
        with pdfium.PdfDocument(output.read_bytes()) as document:
            pixels = document[0].render(scale=2, grayscale=True).to_pil().tobytes()
        deskew = manifest.outputs[0].pages[0].deskew
        results.append((type(plan), plan.outputs[0].pages[0], deskew, boxes, pixels))
    (found_plan, found_page, found_deskew, found_boxes, found_pixels) = results[0]
    (expected_plan, expected_page, expected_deskew, _, expected_pixels) = results[1]
    assert found_plan is expected_plan
    assert found_page.deskew_degrees == expected_page.deskew_degrees == 1.0
    assert getattr(found_page, "deskew_scale", 1.0) == getattr(expected_page, "deskew_scale", 1.0)
    assert found_deskew == expected_deskew
    # The output page keeps the effective boxes of its source page.
    assert found_boxes[0] == found_boxes[1]
    assert found_pixels == expected_pixels
    assert inherited.read_bytes() == before


@pytest.mark.parametrize("variant", MISREAD_REGION)
def test_page_class_is_measured_over_the_inherited_visible_region(tmp_path, variant):
    from iceshelf_capture.native_ocr import classify
    from iceshelf_capture.native_raster import resolve_boxes

    data = scan(tmp_path / "scan.pdf", *VARIANTS[variant]).read_bytes()
    with pdfium.PdfDocument(data) as document:
        page = document[0]
        getters = (page.get_mediabox(), page.get_cropbox())
        page.close()
        # PDFium's page-level getters miss the inherited box, so the image seems to cover
        # less than half of the page: the page would count as empty and get no OCR or deskew.
        assert classify(document, 1, boxes=getters)[0] == "empty"
        kind, count, coverage = classify(document, 1, boxes=resolve_boxes(data, (1,))[1])
    assert (kind, count) == ("scanned", 0)
    assert coverage == pytest.approx(1.0)


def test_page_level_boxes_resolve_to_the_values_pdfium_reads(tmp_path):
    """Page-level boxes keep the geometry they had: PDFium's single-precision values."""
    from iceshelf_capture.native_raster import resolve_boxes

    path = tmp_path / "a4.pdf"
    with pikepdf.new() as pdf:
        pdf.add_blank_page(page_size=(595.2, 841.92))
        pdf.pages[0].obj.CropBox = Array([12.3, 45.6, 580.1, 800.7])
        pdf.save(path)
    data = path.read_bytes()
    with pdfium.PdfDocument(data) as document:
        page = document[0]
        expected = (page.get_mediabox(), page.get_cropbox())
        page.close()
    assert resolve_boxes(data, (1,)) == {1: expected}


def test_raster_size_still_refuses_geometry_that_pdfium_does_not_render(tmp_path):
    """The check compares the resolved geometry with PDFium's raster and fails closed."""
    from iceshelf_capture.native_raster import RasterBudget, render_page

    data = scan(tmp_path / "scan.pdf", "tree").read_bytes()
    letter = ((0.0, 0.0, 612.0, 792.0), (0.0, 0.0, 612.0, 792.0))
    with pdfium.PdfDocument(data) as document:
        with pytest.raises(IsolationError) as caught:
            render_page(document, 1, 72.0, RasterBudget(), boxes=letter)
    assert caught.value.code == "OUTPUT_INVALID"
    assert caught.value.context == {"check": "raster_size"}


def raw_pdf(crop: bytes, place: str) -> bytes:
    """A one-page PDF written byte by byte, so the CropBox keeps the exact tokens given."""
    page_box = b" /CropBox " + crop if place == "page" else b""
    tree_box = b" /CropBox " + crop if place == "tree" else b""
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 /MediaBox [0 0 200 300]" + tree_box + b" >>",
        b"<< /Type /Page /Parent 2 0 R" + page_box + b" /Resources << >> >>",
    ]
    out = bytearray(b"%PDF-1.7\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1,
        xref,
    )
    return bytes(out)


@pytest.mark.parametrize(
    "value",
    [
        b"[0 0 595]",
        b"/Box",
        b"[0 0 (a) 842]",
        b"[true 0 150 250]",
        b"[0 0 400000000000000000000000000000000000000.5 250]",
    ],
    ids=["three-numbers", "name", "string-item", "boolean-item", "beyond-single-precision"],
)
@pytest.mark.parametrize("place", ["page", "tree"])
def test_an_unreadable_box_is_an_input_error(value, place):
    from iceshelf_capture.native_raster import resolve_boxes

    data = raw_pdf(value, place)
    with pytest.raises(CaptureError, match="invalid MediaBox or CropBox"):
        resolve_boxes(data, (1,))
    # The well-formed twin of the same file resolves, with the box where it was placed.
    assert resolve_boxes(raw_pdf(b"[30 50 150 250]", place), (1,)) == {
        1: ((0.0, 0.0, 200.0, 300.0), (30.0, 50.0, 150.0, 250.0))
    }


def test_a_page_beyond_the_document_is_an_input_error(tmp_path):
    from iceshelf_capture.native_raster import resolve_boxes

    data = scan(tmp_path / "scan.pdf").read_bytes()
    for number in (0, 2):
        with pytest.raises(CaptureError, match=f"Page {number} does not exist"):
            resolve_boxes(data, (number,))


def test_a_page_image_refuses_input_the_parser_cannot_read_without_repair(tmp_path):
    """Boxes come from QPDF without repair, so PDFium's repair no longer renders such a file.

    Ink and recognition reach the worker only after the inventory has read the file the
    same way; a page image has no inventory before it and is refused at box resolution.
    """
    data = raw_pdf(b"[30 50 150 250]", "tree")
    broken = data[: data.rindex(b"startxref")] + b"startxref\n5\n%%EOF\n"
    with pdfium.PdfDocument(broken) as document:
        assert len(document) == 1  # PDFium alone would repair and render it
    path = tmp_path / "broken.pdf"
    path.write_bytes(broken)
    with pytest.raises(IsolationError) as caught:
        render_page_image(path, 1, dpi=100, longest_edge=2000, isolation=ISOLATION)
    assert caught.value.code == "INPUT_REJECTED"
    assert path.read_bytes() == broken
