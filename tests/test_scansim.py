"""Scan simulation stays deterministic and its point mapping matches the distorted raster."""

import pypdfium2 as pdfium
import pytest
import zxingcpp

from corpus.scansim import Distortion, simulate
from corpus.testpack import _FORMATS, PAGE_H, PAGE_W, build

SCALE = 300 / 72
SIZE = (PAGE_W, PAGE_H)
HARSH = Distortion(
    skew_degrees=3.0,
    shift=(6.0, -4.0),
    blur_radius=0.8,
    noise_amplitude=24.0,
    contrast=0.85,
    jpeg_quality=70,
)


@pytest.fixture(scope="module")
def pages():
    template, labels = build()
    data = simulate(template, [HARSH, Distortion(upside_down=True, skew_degrees=-2.0)])
    assert data == simulate(template, [HARSH, Distortion(upside_down=True, skew_degrees=-2.0)])
    document = pdfium.PdfDocument(data)
    images = [
        document[i].render(scale=SCALE, grayscale=True).to_pil().convert("L")
        for i in range(len(document))
    ]
    for index in range(len(document)):  # image-only pages: no text layer survives
        text_page = document[index].get_textpage()
        assert not text_page.get_text_range().strip()
        text_page.close()
    document.close()
    return labels, images


def test_mapping_is_identity_without_distortion():
    assert Distortion().map((100.0, 200.0), SIZE) == pytest.approx((100.0, 200.0))
    upside = Distortion(upside_down=True).map((100.0, 200.0), SIZE)
    assert upside == pytest.approx((PAGE_W - 100.0, PAGE_H - 200.0))


def test_codes_and_anchors_follow_the_mapping(pages):
    labels, images = pages
    for sheet in labels.sheets:
        distortion = (
            HARSH if sheet.sheet_number == 1 else Distortion(upside_down=True, skew_degrees=-2.0)
        )
        image = images[sheet.sheet_number - 1]
        for cx, cy in sheet.anchors:
            x, y = distortion.map((cx, cy), SIZE)
            assert image.getpixel((round(x * SCALE), round(y * SCALE))) < 110
        found = zxingcpp.read_barcodes(image)
        large = [code for code in sheet.codes if code.module_mm >= 1.0 or sheet.kind == "separator"]
        for code in large:
            match = [
                r for r in found if r.text == code.value and r.format == _FORMATS[code.symbology]
            ]
            assert match, f"sheet {sheet.sheet_number}: {code.value} lost in simulation"
            if code.symbology in ("QRCode", "DataMatrix"):
                p = match[0].position
                corners = (p.top_left, p.top_right, p.bottom_right, p.bottom_left)
                cx = sum(c.x for c in corners) / 4 / SCALE
                cy = sum(c.y for c in corners) / 4 / SCALE
                box = code.box
                expected = distortion.map(((box[0] + box[2]) / 2, (box[1] + box[3]) / 2), SIZE)
                assert (cx, cy) == pytest.approx(expected, abs=3.0)
