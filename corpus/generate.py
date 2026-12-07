"""Deterministic generators for the synthetic corpus cases and a write-once CLI.

Every generator uses pikepdf only (like examples/make_sample.py), saves with
``deterministic_id=True``, and writes files exclusively with mode ``xb`` so
existing files are never overwritten. Run from the repository root:

    python -m corpus.generate OUTPUT_DIR
"""

import argparse
import io
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

import pikepdf

from corpus.labels import CorpusCase, CorpusLabels, CorpusPage
from examples.make_sample import sample_bytes

CASES_PATH = Path(__file__).resolve().parent / "synthetic" / "cases.json"

Generator = Callable[[Sequence[CorpusPage]], bytes]


def _save(pdf: pikepdf.Pdf) -> bytes:
    stream = io.BytesIO()
    pdf.save(stream, deterministic_id=True)
    return stream.getvalue()


def _new_font(pdf: pikepdf.Pdf) -> pikepdf.Object:
    return pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name.Font,
            Subtype=pikepdf.Name.Type1,
            BaseFont=pikepdf.Name.Helvetica,
        )
    )


def _text_content(text: str | None) -> str:
    if text is None:
        return ""
    return f"BT /F1 20 Tf 25 340 Td ({text}) Tj ET\n"


def sample_three_pages(pages: Sequence[CorpusPage]) -> bytes:
    """Reference the existing 3-page sample from examples/make_sample.py (read only)."""
    return sample_bytes()


def clean_text_pages(pages: Sequence[CorpusPage]) -> bytes:
    """Digital text pages; a page with ``text=None`` is a truly blank page."""
    with pikepdf.Pdf.new() as pdf:
        font = _new_font(pdf)
        for spec in pages:
            page = pdf.add_blank_page(page_size=(300, 400))
            page.obj.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))
            page.obj.Contents = pdf.make_stream(_text_content(spec.text).encode("ascii"))
            if spec.rotation_clockwise:
                page.rotate(spec.rotation_clockwise, relative=False)
        return _save(pdf)


def raster_scan_pages(pages: Sequence[CorpusPage]) -> bytes:
    """Scanned-like pages: a generated grayscale raster with an optional text marker.

    A page with ``text=None`` carries only a near-white raster (pixel values >= 245),
    like a blank sheet from a scanner, and no extractable text.
    """
    with pikepdf.Pdf.new() as pdf:
        font = _new_font(pdf)
        for index, spec in enumerate(pages, 1):
            image = pdf.make_stream(_raster_bytes(index, blank=spec.text is None))
            image.Type = pikepdf.Name.XObject
            image.Subtype = pikepdf.Name.Image
            image.Width = 64
            image.Height = 80
            image.ColorSpace = pikepdf.Name.DeviceGray
            image.BitsPerComponent = 8
            content = "q 300 0 0 400 0 0 cm /Im0 Do Q\n" + _text_content(spec.text)
            page = pdf.add_blank_page(page_size=(300, 400))
            page.obj.Resources = pikepdf.Dictionary(
                Font=pikepdf.Dictionary(F1=font),
                XObject=pikepdf.Dictionary(Im0=pdf.make_indirect(image)),
            )
            page.obj.Contents = pdf.make_stream(content.encode("ascii"))
            if spec.rotation_clockwise:
                page.rotate(spec.rotation_clockwise, relative=False)
        return _save(pdf)


def _raster_bytes(page_number: int, *, blank: bool = False) -> bytes:
    """Deterministic grayscale pattern derived only from the page position.

    A blank page gets near-white scanner noise (245-251) instead of the full-range pattern.
    """
    if blank:
        return bytes(245 + (x * 7 + y * 13 + page_number) % 7 for y in range(80) for x in range(64))
    return bytes((x * 7 + y * 13 + page_number * 29) % 256 for y in range(80) for x in range(64))


GENERATORS: dict[str, Generator] = {
    "sample_three_pages": sample_three_pages,
    "clean_text_pages": clean_text_pages,
    "raster_scan_pages": raster_scan_pages,
}


def load_cases(path: Path = CASES_PATH) -> CorpusLabels:
    """Load and strictly validate the label file."""
    return CorpusLabels.model_validate_json(path.read_bytes())


def generate_case_bytes(case: CorpusCase) -> bytes:
    try:
        generator = GENERATORS[case.generator]
    except KeyError:
        raise KeyError(
            f"Case {case.case_id!r} names unknown generator {case.generator!r}."
        ) from None
    return generator(case.pages)


def write_case_pdf(case: CorpusCase, output_dir: Path) -> Path:
    """Write one case PDF into an existing or new directory; never overwrite."""
    output_dir.mkdir(parents=True, exist_ok=True)
    path = output_dir / f"{case.case_id}.pdf"
    with path.open("xb") as stream:
        stream.write(generate_case_bytes(case))
    return path


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output_dir", type=Path)
    args = parser.parse_args(argv)
    labels = load_cases()
    try:
        for case in labels.cases:
            write_case_pdf(case, args.output_dir)
    except FileExistsError as error:
        print(f"Refusing to overwrite an existing file: {error.filename}", file=sys.stderr)
        return 1
    print(f"Wrote {len(labels.cases)} case PDFs into {args.output_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
