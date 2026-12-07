"""Synthetic layered PDFs and independent PDFium pixel probes."""

import pikepdf
import pypdfium2 as pdfium
from pikepdf import Array, Dictionary, Name, String


def layered_pdf(path, *, base="/ON", intent="/View", configs=True):
    with pikepdf.new() as pdf:
        on, off = [
            pdf.make_indirect(
                Dictionary(
                    Type=Name.OCG,
                    Name=String(label),
                    Usage=Dictionary(
                        Print=Dictionary(PrintState=Name.ON if label == "Visible" else Name.OFF)
                    ),
                )
            )
            for label in ("Visible", "Hidden")
        ]
        for _ in range(2):
            page = pdf.add_blank_page(page_size=(100, 100))
            page.Resources = Dictionary(Properties=Dictionary(On=on, Off=off))
            page.Contents = pdf.make_stream(
                b"/OC /On BDC 0 0 0 rg 10 10 20 20 re f EMC\n"
                b"/OC /Off BDC 1 0 0 rg 50 10 20 20 re f EMC\n"
            )
        default = Dictionary(
            BaseState=Name(base),
            Intent=Name(intent),
            Order=Array([String("Layers"), on, Array([String("Nested"), off])]),
            RBGroups=Array([Array([on, off])]),
            Locked=Array([off]),
            AS=Array(
                [Dictionary(Event=Name.Print, Category=Array([Name.Print]), OCGs=Array([on, off]))]
            ),
        )
        default.ON = Array([on]) if base == "/OFF" else Array()
        default.OFF = Array([off]) if base == "/ON" else Array()
        pdf.Root.OCProperties = Dictionary(OCGs=Array([on, off]), D=default)
        if configs:
            pdf.Root.OCProperties.Configs = Array(
                [Dictionary(Name=String("Alternate"), BaseState=Name.OFF)]
            )
        pdf.save(path)
    return path


def rendered_pixels(path, page_number=0):
    with pdfium.PdfDocument(path) as doc:
        page = doc[page_number]
        bitmap = page.render(scale=1)
        image = bitmap.to_pil().convert("RGB")
        # PDF coordinates have their origin at bottom-left; PIL at top-left.
        result = image.getpixel((20, 80)), image.getpixel((60, 80))
        bitmap.close()
        page.close()
        return result


def assert_visibility(path, page_number=0):
    assert rendered_pixels(path, page_number) == ((0, 0, 0), (255, 255, 255))
