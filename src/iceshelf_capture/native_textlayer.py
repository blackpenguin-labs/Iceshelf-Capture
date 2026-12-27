"""Child-only glyphless font embedding, append-only writing and fresh verification."""

import hashlib
import io
from pathlib import Path

import pikepdf
import pypdfium2 as pdfium

from iceshelf_capture.errors import CaptureError, output_invalid
from iceshelf_capture.native_ops import _open, _save, page_digest
from iceshelf_capture.native_page_values import content_streams, crop_box, media_box
from iceshelf_capture.native_textlayer_preservation import check_catalog, check_preserved, same
from iceshelf_capture.native_textlayer_state import (
    balanced,
    font_name_taken,
    placement_error,
)
from iceshelf_capture.ocr_data import INVALID_FONT, TESSDATA_PATHS
from iceshelf_capture.publication import canonical_json, sha256
from iceshelf_capture.textlayer_stream import FONT_NAME, alphabet, program
from iceshelf_capture.worker_protocol import Engine, EngineVersions

ALLOWED = {"q", "Q", "BT", "ET", "Tf", "Tr", "Tz", "Tm", "Tj", "TJ"}


def font_data() -> bytes:
    for directory in TESSDATA_PATHS:
        path = directory / "pdf.ttf"
        if path.is_file() and not path.is_symlink():
            data = path.read_bytes()
            if not 1 <= len(data) <= 1024 * 1024:
                continue
            return data
    raise CaptureError(INVALID_FONT)


def font_info():
    return Engine(
        name="tesseract-glyphless", version="1", parameters={"sha256": sha256(font_data())}
    )


def versions():
    return EngineVersions(pikepdf=pikepdf.__version__, qpdf=pikepdf.__libqpdf_version__)


def make_font(pdf, codes, data):
    cmap = [
        "/CIDInit /ProcSet findresource begin",
        "12 dict begin",
        "begincmap",
        "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def",
        "/CMapName /SPCAPUnicode def",
        "/CMapType 2 def",
        "1 begincodespacerange",
        "<0000> <FFFF>",
        "endcodespacerange",
    ]
    pairs = list(codes.items())
    for offset in range(0, len(pairs), 100):
        block = pairs[offset : offset + 100]
        cmap.append(f"{len(block)} beginbfchar")
        cmap.extend(
            f"<{cid:04X}> <{char.encode('utf-16-be').hex().upper()}>" for char, cid in block
        )
        cmap.append("endbfchar")
    cmap.extend(["endcmap", "CMapName currentdict /CMap defineresource pop", "end", "end"])
    font_file = pdf.make_stream(data)
    font_file["/Length1"] = len(data)
    descriptor = pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name.FontDescriptor,
            FontName=pikepdf.Name.SPCAPGlyphless,
            Flags=4,
            FontBBox=[0, 0, 1000, 1000],
            ItalicAngle=0,
            Ascent=1000,
            Descent=0,
            CapHeight=1000,
            StemV=80,
            FontFile2=font_file,
        )
    )
    # Tesseract's synthetic glyph 1 supplies character bounds, not letter shapes.
    # Glyph 0 has no advance/bounds and PDFium drops rotated text mapped to it.
    # Rendering mode 3 keeps glyph 1 invisible (as in Tesseract's PDF renderer).
    cidmap = pdf.make_stream(b"\0\0" + b"\0\1" * len(codes))
    cid = pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name.Font,
            Subtype=pikepdf.Name.CIDFontType2,
            BaseFont=pikepdf.Name.SPCAPGlyphless,
            CIDSystemInfo=pikepdf.Dictionary(Registry="Adobe", Ordering="Identity", Supplement=0),
            FontDescriptor=descriptor,
            DW=1000,
            CIDToGIDMap=cidmap,
        )
    )
    return pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name.Font,
            Subtype=pikepdf.Name.Type0,
            BaseFont=pikepdf.Name.SPCAPGlyphless,
            Encoding=pikepdf.Name("/Identity-H"),
            DescendantFonts=[cid],
            ToUnicode=pdf.make_stream(("\n".join(cmap) + "\n").encode("ascii")),
        )
    )


def check_source(pdf, output, data):
    if sha256(data) != output.source_sha256 or len(pdf.pages) != len(output.pages):
        raise output_invalid("textlayer_source")
    for page, planned in zip(pdf.pages, output.pages, strict=True):
        if (
            page_digest(page) != planned.source_digest
            or tuple(float(v) for v in page.mediabox) != planned.media_box
            or int(page.obj.get("/Rotate", 0)) % 360 != planned.rotation_clockwise
        ):
            raise output_invalid("textlayer_source")


def transform(request):
    from iceshelf_capture.artifact_store import _read

    output = request.layer_output
    data = _read(Path(request.input_path), request.limits.file_size_bytes)
    font = font_data()
    if sha256(font) != request.font_sha256:
        raise output_invalid("textlayer_font")
    with _open(data) as pdf:
        check_source(pdf, output, data)
        codes = alphabet(output.pages)
        embedded = make_font(pdf, codes, font)
        for page, planned in zip(pdf.pages, output.pages, strict=True):
            if planned.decision == "skip":
                continue
            if not balanced(page):
                raise output_invalid("textlayer_page_state")
            if font_name_taken(page):
                raise CaptureError("Reserved text-layer font resource already exists.")
            resources = pikepdf.Dictionary(page.obj.get("/Resources", pikepdf.Dictionary()))
            fonts = pikepdf.Dictionary(resources.get("/Font", pikepdf.Dictionary()))
            fonts[FONT_NAME] = embedded
            resources["/Font"] = fonts
            page.obj["/Resources"] = resources
            content = program(planned, codes)
            if sha256(content) != planned.stream_sha256:
                raise output_invalid("textlayer_program")
            page.obj["/Contents"] = pikepdf.Array(
                [pdf.make_stream(b"q\n"), *content_streams(page), pdf.make_stream(content)]
            )
        _save(pdf, request.output_path)
    return versions()


def normalized(text):
    return " ".join(text.split())


def check_text(document, index, planned):
    """The planned lines are extracted from the page, each on its planned position."""
    page = document[index]
    textpage = page.get_textpage()
    try:
        placement_error(textpage, planned)
        text = normalized(textpage.get_text_bounded())
        if any(normalized(line.text) not in text for line in planned.lines):
            raise output_invalid("textlayer_text")
    finally:
        textpage.close()
        page.close()


def probe_text(request):
    """Name the pages whose lines ``check_text`` would refuse after Apply.

    Each page is written as an empty page with the boxes, the rotation and the text program of
    the real one and a font of its own, so that no page decides about another one. It is read
    back with the same check as the finished derivative.
    So planning and verification cannot disagree about which text survives.
    """
    from iceshelf_capture.artifact_store import _read

    source = _read(Path(request.input_path), request.limits.file_size_bytes)
    buffer, written, refused = io.BytesIO(), [], {}
    with _open(source) as original, pikepdf.new() as pdf:
        data = font_data()
        for page in request.layer_output.pages:
            try:
                codes = alphabet([page])
            except CaptureError:
                # More characters than one font holds: no derivative can carry this page.
                refused[str(page.page_number)] = "unverifiable_text"
                continue
            before = original.pages[page.page_number - 1]
            pdf.add_blank_page(page_size=(100, 100))
            target = pdf.pages[-1].obj
            target["/MediaBox"] = pikepdf.Array(media_box(before))
            target["/CropBox"] = pikepdf.Array(crop_box(before))
            target["/Rotate"] = page.rotation_clockwise
            target["/Resources"] = pikepdf.Dictionary(
                Font=pikepdf.Dictionary({FONT_NAME: make_font(pdf, codes, data)})
            )
            target["/Contents"] = pikepdf.Array(
                [pdf.make_stream(b"q\n"), pdf.make_stream(program(page, codes))]
            )
            written.append(page)
        pdf.save(buffer)
    if written:
        with pdfium.PdfDocument(buffer.getvalue()) as document:
            for index, page in enumerate(written):
                try:
                    check_text(document, index, page)
                except CaptureError:
                    refused[str(page.page_number)] = "unverifiable_text"
    return Engine(name="textlayer-text", version="1", parameters=refused)


def verify(request):
    from iceshelf_capture.artifact_store import _read

    source = _read(Path(request.input_paths[0]), request.limits.file_size_bytes)
    derivative = _read(Path(request.input_paths[1]), request.limits.file_size_bytes)
    output = request.layer_output
    if sha256(font_data()) != request.font_sha256:
        raise output_invalid("textlayer_font")
    codes = alphabet(output.pages)
    with _open(source) as original, _open(derivative) as pdf:
        check_source(original, output, source)
        if len(pdf.pages) != len(output.pages):
            raise output_invalid("textlayer_structure")
        check_catalog(original, pdf)
        expected_font = make_font(pdf, codes, font_data())
        page_refs = tuple(
            {page.obj.objgen: index for index, page in enumerate(document.pages)}
            for document in (original, pdf)
        )
        for page, before, planned in zip(pdf.pages, original.pages, output.pages, strict=True):
            if (
                list(page.mediabox) != list(before.mediabox)
                or list(page.cropbox) != list(before.cropbox)
                or int(page.obj.get("/Rotate", 0)) % 360 != planned.rotation_clockwise
            ):
                raise output_invalid("textlayer_structure")
            check_preserved(before, page, planned.decision == "add", page_refs=page_refs)
            if planned.decision == "skip":
                if page_digest(page) != planned.source_digest:
                    raise output_invalid("textlayer_structure")
                continue
            if not same(page.obj.Resources.Font[FONT_NAME], expected_font):
                raise output_invalid("textlayer_structure")
            contents = content_streams(page)
            old = content_streams(before)
            if (
                len(contents) != len(old) + 2
                or contents[0].read_bytes() != b"q\n"
                or not balanced(before)
                or any(
                    a.read_bytes() != b.read_bytes()
                    for a, b in zip(contents[1:-1], old, strict=True)
                )
            ):
                raise output_invalid("textlayer_structure")
            digest = hashlib.sha256()
            for stream in contents[1:-1]:
                digest.update(stream.read_bytes())
            digest.update(canonical_json([float(v) for v in page.mediabox]))
            last = contents[-1].read_bytes()
            if (
                digest.hexdigest() != planned.source_digest
                or sha256(last) != planned.stream_sha256
                or last != program(planned, codes)
            ):
                raise output_invalid("textlayer_structure")
            parsed = pikepdf.parse_content_stream(contents[-1])
            if (
                not parsed
                or str(parsed[0].operator) != "Q"
                or any(
                    str(op) not in ALLOWED - {"q", "Q"} or (str(op) == "Tr" and list(args) != [3])
                    for args, op in parsed[1:]
                )
            ):
                raise output_invalid("textlayer_structure")
    # Independent text extraction in this fresh worker, never the writing process.
    with pdfium.PdfDocument(derivative) as doc:
        for index, planned in enumerate(output.pages):
            if planned.decision == "add":
                check_text(doc, index, planned)
    return versions()
