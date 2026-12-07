"""The printable test pack decodes back to its own labels (codes, positions, text, anchors)."""

from pathlib import Path

import pypdfium2 as pdfium
import pytest
import zxingcpp

from corpus.testpack import _FORMATS, PAGE_H, PAGE_W, PackLabels, build, main

DPI = 300
SCALE = DPI / 72


@pytest.fixture(scope="module")
def pack() -> tuple[bytes, PackLabels]:
    return build()


def _center(box: tuple[float, float, float, float]) -> tuple[float, float]:
    return ((box[0] + box[2]) / 2, (box[1] + box[3]) / 2)


def test_build_is_deterministic(pack):
    data, labels = pack
    again, again_labels = build()
    assert again == data and again_labels == labels
    assert labels.separator_value == "SPCAP:SEP:v2"
    assert [sheet.sheet_number for sheet in labels.sheets] == [1, 2, 3, 4, 5, 6]


def test_every_code_decodes_at_its_labeled_position(pack):
    data, labels = pack
    document = pdfium.PdfDocument(data)
    try:
        for sheet in labels.sheets:
            page = document[sheet.sheet_number - 1]
            assert (page.get_width(), page.get_height()) == pytest.approx((PAGE_W, PAGE_H))
            image = page.render(scale=SCALE, grayscale=True).to_pil().convert("L")
            found = zxingcpp.read_barcodes(image)
            for code in sheet.codes:
                matches = [
                    result
                    for result in found
                    if result.text == code.value and result.format == _FORMATS[code.symbology]
                ]
                assert matches, f"sheet {sheet.sheet_number}: {code.value} not decoded"
                corners = [
                    matches[0].position.top_left,
                    matches[0].position.top_right,
                    matches[0].position.bottom_right,
                    matches[0].position.bottom_left,
                ]
                cx = sum(point.x for point in corners) / 4 / SCALE
                cy = sum(point.y for point in corners) / 4 / SCALE
                expected = _center(code.box)
                if code.symbology in ("QRCode", "DataMatrix"):
                    assert (cx, cy) == pytest.approx(expected, abs=2.0)
                else:  # linear positions are a scan line; only the horizontal center is exact
                    assert cx == pytest.approx(expected[0], abs=2.0)
                    assert code.box[1] <= cy <= code.box[3]
            for cx, cy in sheet.anchors:
                assert image.getpixel((round(cx * SCALE), round(cy * SCALE))) < 64
            for mark in sheet.marks:
                assert mark.size == pytest.approx(14.17, abs=0.01)
                assert (
                    image.getpixel((round(mark.center[0] * SCALE), round(mark.center[1] * SCALE)))
                    < 64
                )
        assert [bool(sheet.marks) for sheet in labels.sheets] == [
            False,
            False,
            False,
            True,
            False,
            False,
        ]  # only the form sheet carries its specific registration marks (#9)
    finally:
        document.close()


def test_text_layer_holds_every_labeled_line(pack):
    data, labels = pack
    document = pdfium.PdfDocument(data)
    try:
        for sheet in labels.sheets:
            text_page = document[sheet.sheet_number - 1].get_textpage()
            text = " ".join(text_page.get_text_range().split())
            text_page.close()
            for line in sheet.lines:
                assert line.text in text
        form = labels.sheets[3]
        assert {zone.name for zone in form.zones} >= {"invoice_number", "iban", "amount"}
        assert any("ß" in line.text and "Ä" in line.text for line in labels.sheets[4].lines)
    finally:
        document.close()


def test_cli_writes_pdf_and_labels_once(tmp_path: Path, pack):
    assert main([str(tmp_path)]) == 0
    assert (tmp_path / "testpack-v2.pdf").read_bytes() == pack[0]
    stored = PackLabels.model_validate_json((tmp_path / "testpack-v2.json").read_bytes())
    assert stored == pack[1]
    with pytest.raises(FileExistsError):
        main([str(tmp_path)])
