"""Printable test pack (#4, S1c): separator sheets, codes, a form, and OCR reference text.

The owner prints the pack, scans it with the production scanner (some sheets straight, some
skewed or upside down, mixed with real documents), and the expected values come from this
template instead of private content. ``testpack-labels/1`` records every code, form zone,
text line, and the four corner anchors in ``page-points/1`` (PDF points, top-left origin,
y downward). The anchors let an evaluation measure the true skew of a scanned sheet.

Usage: python -m corpus.testpack OUTPUT_DIR
"""

import argparse
import sys
from collections.abc import Callable, Sequence
from io import BytesIO
from pathlib import Path
from typing import Literal

import pikepdf
import zxingcpp
from pydantic import Field

from corpus.labels import Record

VERSION = "v2"
PAGE_W = 595.2756  # A4 in points
PAGE_H = 841.8898
MM = 72 / 25.4
SEPARATOR_VALUE = f"SPCAP:SEP:{VERSION}"
ANCHOR_MM = 6.0
ANCHOR_INSET_MM = 12.0

Point = tuple[float, float]
Box = tuple[float, float, float, float]  # page-points/1: x0, y0 (top), x1, y1 (bottom)
Symbology = Literal["QRCode", "DataMatrix", "Code128", "EAN13", "Code39"]
Kind = Literal[
    "separator",
    "codes-matrix",
    "codes-linear",
    "form",
    "text",
    "margin",
]


class Code(Record):
    symbology: Symbology
    value: str
    module_mm: float = Field(gt=0)
    box: Box  # the symbol without its quiet zone
    contrast: Literal["full", "low"] = "full"


class Zone(Record):
    name: str
    value: str
    box: Box


class Mark(Record):
    """A sheet-specific registration mark: a solid square at ``center`` (points)."""

    center: Point
    size: float  # side length in points


class Line(Record):
    text: str
    origin: Point  # left end of the baseline
    font_size: float


class Sheet(Record):
    sheet_number: int = Field(gt=0)
    kind: Kind
    anchors: tuple[
        Point, Point, Point, Point
    ]  # centers: top-left, top-right, bottom-right, bottom-left
    codes: tuple[Code, ...] = ()
    zones: tuple[Zone, ...] = ()
    lines: tuple[Line, ...] = ()
    # Sheet-specific marks beyond the shared corner anchors, so a recognition profile can
    # tell one sheet apart from the others even on raster scans without a text layer (#9).
    marks: tuple[Mark, ...] = ()


class PackLabels(Record):
    schema_version: Literal["testpack-labels/1"] = "testpack-labels/1"
    version: str
    coordinate_basis: Literal["page-points/1"] = "page-points/1"
    page_size: Point = (PAGE_W, PAGE_H)
    separator_value: str
    sheets: tuple[Sheet, ...]


_FORMATS = {
    "QRCode": zxingcpp.BarcodeFormat.QRCode,
    "DataMatrix": zxingcpp.BarcodeFormat.DataMatrix,
    "Code128": zxingcpp.BarcodeFormat.Code128,
    "EAN13": zxingcpp.BarcodeFormat.EAN13,
    "Code39": zxingcpp.BarcodeFormat.Code39,
}


def _pdf_string(text: str) -> str:
    raw = text.encode("cp1252").decode("latin-1")
    return raw.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


class _Canvas:
    """One page under construction: PDF operators plus the labels for what was drawn."""

    def __init__(self, pdf: pikepdf.Pdf, font: pikepdf.Object, number: int, kind: Kind):
        self.pdf, self.font, self.number, self.kind = pdf, font, number, kind
        self.ops: list[str] = []
        self.images: dict[str, pikepdf.Object] = {}
        self.codes: list[Code] = []
        self.zones: list[Zone] = []
        self.lines: list[Line] = []
        self.marks: list[Mark] = []
        inset, size = ANCHOR_INSET_MM * MM, ANCHOR_MM * MM
        centers = []
        for x, y in ((inset, inset), (PAGE_W - inset - size, inset)):
            centers.append((x + size / 2, y + size / 2))
        for x, y in (
            (PAGE_W - inset - size, PAGE_H - inset - size),
            (inset, PAGE_H - inset - size),
        ):
            centers.append((x + size / 2, y + size / 2))
        for cx, cy in centers:
            self.ops.append(
                f"0 g {cx - size / 2:.3f} {PAGE_H - cy - size / 2:.3f} {size:.3f} {size:.3f} re f"
            )
        self.anchors = tuple(centers)
        self.text(f"SPCAP testpack {VERSION} - sheet {number} - {kind}", 22, 285, 7)

    def text(self, text: str, x_mm: float, y_mm: float, size: float) -> None:
        x, y = x_mm * MM, y_mm * MM
        self.ops.append(
            f"0 g BT /F1 {size:g} Tf {x:.3f} {PAGE_H - y:.3f} Td ({_pdf_string(text)}) Tj ET"
        )
        self.lines.append(Line(text=text, origin=(x, y), font_size=size))

    def box(self, x_mm: float, y_mm: float, w_mm: float, h_mm: float) -> Box:
        x, y, w, h = x_mm * MM, y_mm * MM, w_mm * MM, h_mm * MM
        self.ops.append(f"0 G 0.8 w {x:.3f} {PAGE_H - y - h:.3f} {w:.3f} {h:.3f} re S")
        return (x, y, x + w, y + h)

    def mark(self, x_mm: float, y_mm: float, size_mm: float) -> None:
        """A sheet-specific solid square (left edge, top edge, side length in mm)."""
        x, y, size = x_mm * MM, y_mm * MM, size_mm * MM
        self.ops.append(f"0 g {x:.3f} {PAGE_H - y - size:.3f} {size:.3f} {size:.3f} re f")
        self.marks.append(Mark(center=(x + size / 2, y + size / 2), size=size))

    def code(
        self,
        symbology: Symbology,
        value: str,
        x_mm: float,
        y_mm: float,
        module_mm: float,
        *,
        height_mm: float | None = None,
        contrast: Literal["full", "low"] = "full",
    ) -> None:
        options = {"force_square": True} if symbology == "DataMatrix" else {}
        barcode = zxingcpp.create_barcode(value, _FORMATS[symbology], **options)
        view = memoryview(zxingcpp.write_barcode_to_image(barcode, add_quiet_zones=False))
        assert view.shape is not None
        rows, cols = view.shape
        pixels = bytes(view)
        if height_mm is not None:  # linear: one row of modules, stretched to the bar height
            pixels, rows = pixels[:cols], 1
        if contrast == "low":
            pixels = bytes(110 if value < 128 else 255 for value in pixels)
        image = self.pdf.make_stream(pixels)
        image.Type, image.Subtype = pikepdf.Name.XObject, pikepdf.Name.Image
        image.Width, image.Height = cols, rows
        image.ColorSpace, image.BitsPerComponent = pikepdf.Name.DeviceGray, 8
        image.Interpolate = False
        name = f"Im{len(self.images)}"
        self.images[name] = self.pdf.make_indirect(image)
        x, y = x_mm * MM, y_mm * MM
        w = cols * module_mm * MM
        h = (height_mm if height_mm is not None else rows * module_mm) * MM
        self.ops.append(f"q {w:.3f} 0 0 {h:.3f} {x:.3f} {PAGE_H - y - h:.3f} cm /{name} Do Q")
        self.codes.append(
            Code(
                symbology=symbology,
                value=barcode.text,
                module_mm=module_mm,
                box=(x, y, x + w, y + h),
                contrast=contrast,
            )
        )

    def finish(self) -> Sheet:
        page = self.pdf.add_blank_page(page_size=(PAGE_W, PAGE_H))
        page.obj.Resources = pikepdf.Dictionary(
            Font=pikepdf.Dictionary(F1=self.font),
            XObject=pikepdf.Dictionary({"/" + key: value for key, value in self.images.items()}),
        )
        page.obj.Contents = self.pdf.make_stream("\n".join(self.ops).encode("latin-1"))
        return Sheet(
            sheet_number=self.number,
            kind=self.kind,
            anchors=self.anchors,
            codes=tuple(self.codes),
            zones=tuple(self.zones),
            lines=tuple(self.lines),
            marks=tuple(self.marks),
        )


def _separator(c: _Canvas) -> None:
    c.text("TRENNBLATT / SEPARATOR SHEET", 45, 60, 24)
    c.code("QRCode", SEPARATOR_VALUE, 75, 90, 2.5)
    c.code("Code128", SEPARATOR_VALUE, 45, 180, 0.5, height_mm=18)
    c.text(SEPARATOR_VALUE, 80, 215, 14)


def _codes_matrix(c: _Canvas) -> None:
    c.text("Matrix codes: QR and Data Matrix at three module sizes", 22, 30, 11)
    for row, (size, module) in enumerate((("S", 0.33), ("M", 0.5), ("L", 1.0))):
        y = 45 + row * 60
        c.text(f"Module {module} mm", 22, y - 3, 8)
        c.code("QRCode", f"SPCAP:QR:{size}", 30, y, module)
        c.code("DataMatrix", f"SPCAP:DM:{size}", 110, y, module)
    c.text("Low contrast", 22, 222, 8)
    c.code("QRCode", "SPCAP:QR:GRAY", 30, 225, 0.6, contrast="low")


def _codes_linear(c: _Canvas) -> None:
    c.text("Linear codes: Code 128, EAN-13, Code 39", 22, 30, 11)
    for row, (size, module) in enumerate((("S", 0.25), ("M", 0.375), ("L", 0.5))):
        y = 45 + row * 35
        c.text(f"Code 128, module {module} mm", 22, y - 3, 8)
        c.code("Code128", f"SPCAP-128-{size}", 30, y, module, height_mm=15)
    c.text("EAN-13, module 0.33 mm", 22, 152, 8)
    c.code("EAN13", "400638133393", 30, 155, 0.33, height_mm=20)
    c.text("Code 39, module 0.33 mm", 22, 192, 8)
    c.code("Code39", "SPCAP39", 30, 195, 0.33, height_mm=15)


FORM_FIELDS = (
    ("invoice_number", "Rechnungsnummer", "RE-2026-0042"),
    ("invoice_date", "Rechnungsdatum", "21.10.2026"),
    ("customer_number", "Kundennummer", "K-104711"),
    ("amount", "Gesamtbetrag", "1.234,56 EUR"),
    ("iban", "IBAN", "DE89 3704 0044 0532 0131 00"),
    ("reference", "Verwendungszweck", "Testrechnung SPCAP Größe Übergabe"),
)


def _form(c: _Canvas) -> None:
    # Form-specific registration marks (#9): unlike the shared corner anchors, these exist
    # only on the form sheet, so a form profile rejects every other sheet before reading
    # zones, and the asymmetric placement breaks the 180 degree symmetry of the corners.
    c.mark(12, 240, 5)
    c.mark(193, 240, 5)
    c.mark(103, 270, 5)
    c.text("Testformular SPCAP - Musterrechnung", 22, 35, 16)
    c.text("Musterfirma GmbH, Beispielstraße 1, 12345 Musterstadt", 22, 45, 9)
    for row, (name, label, value) in enumerate(FORM_FIELDS):
        y = 65 + row * 22
        c.text(label, 22, y + 6, 10)
        box = c.box(70, y, 115, 9)
        c.text(value, 72, y + 6.3, 11)
        c.zones.append(Zone(name=name, value=value, box=box))


OCR_PARAGRAPHS = (
    (12, "Sehr geehrte Damen und Herren, für Ihre Bestellung vom 03.09.2026 danken wir."),
    (12, "Die Lieferung umfasst 17 Stück zu je 12,40 EUR; Größenangaben in Millimetern."),
    (10, "Übermäßige Feuchtigkeit kann Schäden verursachen. Bitte trocken lagern."),
    (10, "Zahlbar innerhalb von 14 Tagen ohne Abzug auf das unten genannte Konto."),
    (8, "Kleindruck: Es gelten unsere Allgemeinen Geschäftsbedingungen, Stand 01/2026."),
    (8, "Äußerst kleine Schrift prüft die Erkennung von ä, ö, ü, ß und Ziffern 0123456789."),
)


def _ocr_text(c: _Canvas) -> None:
    c.text("OCR reference text", 22, 30, 11)
    y = 45.0
    for size, text in OCR_PARAGRAPHS:
        c.text(text, 22, y, size)
        y += size * 0.9 + 6


def _margin(c: _Canvas) -> None:
    """Margin notes near the page edges and a stamp (#12b truncation corpus).

    The notes sit 2-3 mm from the page edges, so an ordinary deskew keeps them inside
    (they return to their template positions), while a scan whose sheet shifted at
    capture gives a deskew that would cut one: compose must reject it. The stamp is
    mid-page ink that no reasonable deskew can lose.
    """
    c.text("SPCAP testpack - margin notes and stamp", 22, 30, 11)
    c.text("Randnotiz oben: Erfassung und Entzerrung", 3, 4.2, 6)
    c.text("Randnotiz unten: Entzerrung prueft den Beschnitt", 120, 291.5, 6)
    c.text("Randnotiz 0042", 192, 148, 6)
    # Stamp: a bordered, double-framed block with bold text, mid-page.
    x, y, w, h = 95 * MM, 118 * MM, 60 * MM, 26 * MM
    c.ops.append(
        f"0 G 1.4 w {x:.3f} {PAGE_H - y - h:.3f} {w:.3f} {h:.3f} re S "
        f"0.9 w {x + 2.2:.3f} {PAGE_H - y - h + 2.2:.3f} {w - 4.4:.3f} {h - 4.4:.3f} re S"
    )
    c.text("SPCAP STEMPEL", 104, 126, 14)
    c.text("Pruefexemplar - nicht freigegeben", 100, 136, 7)


SHEETS: tuple[tuple[Kind, Callable[[_Canvas], None]], ...] = (
    ("separator", _separator),
    ("codes-matrix", _codes_matrix),
    ("codes-linear", _codes_linear),
    ("form", _form),
    ("text", _ocr_text),
    ("margin", _margin),
)


def build() -> tuple[bytes, PackLabels]:
    with pikepdf.Pdf.new() as pdf:
        font = pdf.make_indirect(
            pikepdf.Dictionary(
                Type=pikepdf.Name.Font,
                Subtype=pikepdf.Name.Type1,
                BaseFont=pikepdf.Name.Helvetica,
                Encoding=pikepdf.Name.WinAnsiEncoding,
            )
        )
        sheets = []
        for number, (kind, draw) in enumerate(SHEETS, 1):
            canvas = _Canvas(pdf, font, number, kind)
            draw(canvas)
            sheets.append(canvas.finish())
        pdf.docinfo["/Title"] = f"SPCAP test pack {VERSION}"
        buffer = BytesIO()
        pdf.save(buffer, deterministic_id=True)
    labels = PackLabels(version=VERSION, separator_value=SEPARATOR_VALUE, sheets=tuple(sheets))
    return buffer.getvalue(), labels


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write the printable SPCAP test pack.")
    parser.add_argument("output", type=Path)
    args = parser.parse_args(argv)
    data, labels = build()
    args.output.mkdir(parents=True, exist_ok=True)
    with (args.output / f"testpack-{VERSION}.pdf").open("xb") as stream:
        stream.write(data)
    with (args.output / f"testpack-{VERSION}.json").open("x", encoding="utf-8") as stream:
        stream.write(labels.model_dump_json(indent=1))
    print(f"{len(labels.sheets)} sheets written to {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
