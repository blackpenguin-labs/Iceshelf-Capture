"""Synthetic pages for the orientation measurements: receipts, tables, sparse and blank (#85)."""

import io
import random
from collections.abc import Callable, Sequence

import pikepdf

PAGE = (595.0, 842.0)
WORDS = (
    "Rechnung Lieferung Betrag Beitrag Vertrag Zeitraum Kundennummer Abrechnung Verbrauch "
    "Umsatzsteuer Gesamtbetrag Zahlung Versicherung Bestellung Eingang Konto Monat Werkstatt "
    "Reparatur Montage Material Arbeitszeit Anfahrt Mahnung Angebot Auftrag Termin Unterlagen"
).split()
# Every one of these also reads as characters when the page is upside down.
TWO_WAY = "0 1 6 8 9 00 11 69 96 88 101 609 906 SIS NOON OXO HIH XOX SWIMS".split()

Item = tuple[float, float, float, str, str]  # x, y from the top, size, font, text


def _receipt(r: random.Random) -> list[Item]:
    """A short till receipt: enough text to read, too little for a certain OSD result."""
    items = [(60, 60, 13, "F2", "Musterladen")]
    for row in range(3):
        price = f"{r.randrange(1, 90)},{r.randrange(10, 99)}"
        text = f"{r.choice(WORDS)[:12]:<14}{r.randrange(1, 9)} x {price:>6}"
        items.append((60, 90 + row * 18, 11, "F2", text))
    return [*items, (60, 165, 12, "F2", f"SUMME EUR {r.randrange(100, 900)},{r.randrange(10, 99)}")]


def _numbers(r: random.Random) -> list[Item]:
    return [
        (
            60 + column * 95,
            90 + row * 18,
            10,
            "F1",
            f"{r.randrange(1000, 99999)},{r.randrange(100)}",
        )
        for row in range(20)
        for column in range(5)
    ]


def _short(r: random.Random) -> list[Item]:
    return [
        (70, 120 + row * 18, 11, "F3", " ".join(r.choice(WORDS) for _ in range(5)))
        for row in range(3)
    ]


def _letter(r: random.Random) -> list[Item]:
    head = [(70, 90 + row * 14, 10, "F1", r.choice(WORDS)) for row in range(4)]
    body = [
        (70, 260 + row * 16, 10, "F1", " ".join(r.choice(WORDS) for _ in range(6)))
        for row in range(10)
    ]
    return head + body


def _two_way(r: random.Random) -> list[Item]:
    return [
        (70, 100 + row * 22, 12, "F1", " ".join(r.choice(TWO_WAY) for _ in range(6)))
        for row in range(10)
    ]


def _word(r: random.Random) -> list[Item]:
    return [(200, 400, 30, "F1", "BEZAHLT")]


def _blank(r: random.Random) -> list[Item]:
    return []


READABLE: dict[str, Callable[[random.Random], list[Item]]] = {
    "receipt": _receipt,
    "numbers": _numbers,
    "short": _short,
    "letter": _letter,
}
# No direction can be proved here: these pages must stay as they are.
CONTROLS: dict[str, Callable[[random.Random], list[Item]]] = {
    "two-way": _two_way,
    "word": _word,
    "blank": _blank,
}


def pages(kinds: Sequence[str], *, seed: int = 0) -> bytes:
    """One upright native page per kind; ``simulate`` turns them into scans."""
    with pikepdf.Pdf.new() as pdf:
        fonts = pikepdf.Dictionary(
            {
                f"/F{index}": pikepdf.Dictionary(
                    Type=pikepdf.Name.Font,
                    Subtype=pikepdf.Name.Type1,
                    BaseFont=pikepdf.Name(name),
                    Encoding=pikepdf.Name.WinAnsiEncoding,
                )
                for index, name in enumerate(("/Helvetica", "/Courier", "/Times-Roman"), 1)
            }
        )
        for kind in kinds:
            draw = READABLE.get(kind) or CONTROLS[kind]
            page = pdf.add_blank_page(page_size=PAGE)
            page.obj.Resources = pikepdf.Dictionary(Font=fonts)
            page.obj.Contents = pdf.make_stream(
                "\n".join(
                    f"0 g BT /{font} {size} Tf {x} {PAGE[1] - y} Td ({text}) Tj ET"
                    for x, y, size, font, text in draw(random.Random(f"{kind}-{seed}"))
                ).encode("ascii")
            )
        stream = io.BytesIO()
        pdf.save(stream, deterministic_id=True)
    return stream.getvalue()
