"""Create three distinct, synthetic pages. Page 2 starts rotated 90° clockwise."""

import argparse
import io
from pathlib import Path

import pikepdf


def sample_bytes() -> bytes:
    with pikepdf.Pdf.new() as pdf:
        font = pdf.make_indirect(
            pikepdf.Dictionary(
                Type=pikepdf.Name.Font,
                Subtype=pikepdf.Name.Type1,
                BaseFont=pikepdf.Name.Helvetica,
            )
        )
        for number in range(1, 4):
            page = pdf.add_blank_page(page_size=(300, 400))
            page.obj.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))
            contents = (
                f"BT /F1 20 Tf 25 340 Td (SYNTHETIC PAGE {number}) Tj ET\n"
                f"0.2 0.4 0.6 rg 25 50 {number * 60} 80 re f\n"
            )
            page.obj.Contents = pdf.make_stream(contents.encode("ascii"))
            if number == 2:
                page.rotate(90, relative=False)
        stream = io.BytesIO()
        pdf.save(stream, deterministic_id=True)
        return stream.getvalue()


def make_sample(path: Path) -> None:
    with path.open("xb") as stream:
        stream.write(sample_bytes())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    make_sample(parser.parse_args().output)
