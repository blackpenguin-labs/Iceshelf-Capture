"""Shared pieces of the PDF support matrix tests (#19).

Pages that can be told apart, the operations of the matrix, and checks that read an output
independently: PDFium renders and extracts text, pikepdf reads the boxes. A page count alone
proves nothing here; every occurrence is compared with the source page it has to be.
"""

import hashlib
import io
import json
import math
import os
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

import pikepdf
import pypdfium2 as pdfium
import pytest
from pikepdf import Array, Dictionary, Name

from iceshelf_capture.batch_compose import (
    batch_plan_from_inventories,
    create_batch_plan,
    parse_layout,
)
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.diagnostics import error_report
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.execution import apply_plan
from iceshelf_capture.models import SourceDocument
from iceshelf_capture.models_features import (
    CatalogEntries,
    DocumentFeatures,
    DocumentFeaturesV4,
    FeatureReportV5,
)
from iceshelf_capture.pdf_io import inspect_pdf
from iceshelf_capture.planning import create_plan, plan_from_inventory
from iceshelf_capture.status import run_status
from tests.deskew_fixtures import image_page

PAGE = (200.0, 300.0)
BOXES = ("/MediaBox", "/CropBox", "/BleedBox", "/TrimBox", "/ArtBox")
# The operations of the matrix. ``deskew`` needs scanned pages (``scan_pdf``); ``merge``
# needs two sources; every other operation works on the first source alone.
OPERATIONS = ("rotate", "reorder", "exclude", "split", "merge", "copy", "deskew")
EXCLUSION_REASON = "support matrix"


def _marker(number: int) -> tuple[int, int]:
    """Bottom-left corner of the 40 pt marker of page ``number``; no two pages share it."""
    return 20 + 25 * (number % 5), 40 + 45 * (number % 5)


def identity_pdf(path: Path, count: int = 3, *, label: str = "PAGE", change=None) -> Path:
    """Vector pages that differ in a marker square and in their text ``<label> <number>``.

    ``change(pdf)`` may add a feature before the file is saved. Two inputs of a merge get
    different labels so that an occurrence from the wrong input cannot pass.
    """
    with pikepdf.Pdf.new() as pdf:
        font = pdf.make_indirect(
            Dictionary(Type=Name.Font, Subtype=Name.Type1, BaseFont=Name.Helvetica)
        )
        for number in range(1, count + 1):
            page = pdf.add_blank_page(page_size=PAGE)
            x, y = _marker(number)
            page.obj.Resources = Dictionary(Font=Dictionary(F1=font))
            page.obj.Contents = pdf.make_stream(
                f"0 g {x} {y} 40 40 re f BT /F1 12 Tf 20 270 Td ({label} {number}) Tj ET".encode()
            )
        if change is not None:
            change(pdf)
        pdf.save(path, fix_metadata_version=False)
    return path


def scan_pdf(path: Path, count: int = 3, *, change=None) -> Path:
    """Image-only pages (page class ``scanned``) whose dark block sits at a page-specific place.

    No two pages share a position (at most nine pages), and the blocks stay far enough from
    the edges that a small deskew angle keeps them inside the page. A block is wider than
    high, so its direction shows a turn.
    """
    assert 1 <= count <= 9, "scan_pdf tells at most nine pages apart"
    with pikepdf.Pdf.new() as pdf:
        for number in range(1, count + 1):
            left, top = 30 + 50 * ((number - 1) % 3), 130 + 45 * ((number - 1) // 3)

            def fill(image, left=left, top=top):
                image.paste(0, (left, top, left + 60, top + 24))

            with pikepdf.open(io.BytesIO(image_page(fill, page=PAGE, dpi=72))) as single:
                pdf.pages.append(single.pages[0])
        if change is not None:
            change(pdf)
        pdf.save(path, fix_metadata_version=False)
    return path


@dataclass(frozen=True)
class PageFacts:
    """What an independent reader sees of one page."""

    pixels: str
    text: str
    size: tuple[float, float]
    rotation: int
    boxes: tuple[tuple[str, tuple[float, ...]], ...]
    user_unit: float


def _inherited(page, key):
    node = page
    while node is not None:
        if key in node:
            return node[key]
        node = node.get("/Parent")
    return None


def page_facts(path: Path, index: int, *, turned: int = 0) -> PageFacts:
    """Facts of page ``index`` (from 0), rendered with ``turned`` extra clockwise degrees.

    A source page turned by the rotation a plan adds has to equal the output page as it is:
    both renders go through PDFium with the same effective rotation, so the pixels are
    compared exactly.
    """
    with pdfium.PdfDocument(path) as document:
        page = document[index]
        bitmap = page.render(scale=1, rotation=turned)
        image = bitmap.to_pil().convert("RGB")
        pixels = hashlib.sha256(repr(image.size).encode() + image.tobytes()).hexdigest()
        textpage = page.get_textpage()
        # All characters of the page: text outside the CropBox still identifies it.
        text = " ".join(textpage.get_text_range().split())
        size = (round(page.get_width(), 3), round(page.get_height(), 3))
        rotation = (page.get_rotation() + turned) % 360
        textpage.close()
        bitmap.close()
        page.close()
    if turned in (90, 270):
        size = (size[1], size[0])
    with pikepdf.open(path) as pdf:
        raw = pdf.pages[index].obj
        boxes = tuple(
            (key, tuple(float(value) for value in box))
            for key in BOXES
            if (box := _inherited(raw, key)) is not None
        )
        user_unit = float(_inherited(raw, "/UserUnit") or 1)
    return PageFacts(pixels, text, size, rotation, boxes, user_unit)


def _ink(path: Path, index: int, scale: int = 3) -> tuple[int, float, float, tuple[int, int]]:
    """Dark pixels of a rendered page: their number, the direction of their main axis in
    degrees (clockwise on the displayed page), how pronounced that axis is, and the render size.

    The axis comes from the second moments of the ink. A turn of the page turns it by the same
    angle wherever the pivot is; a shift does not change it.
    """
    with pdfium.PdfDocument(path) as document:
        page = document[index]
        bitmap = page.render(scale=scale)
        mask = bitmap.to_pil().convert("L").point(lambda value: 255 if value < 128 else 0)
        bitmap.close()
        page.close()
    width, height = mask.size
    data = mask.tobytes()
    count = sum_x = sum_y = sum_xx = sum_yy = sum_xy = 0
    for y in range(height):
        row = data[y * width : (y + 1) * width]
        start = row.find(b"\xff")
        while start != -1:
            stop = row.find(b"\x00", start)
            stop = width if stop == -1 else stop
            run = stop - start
            run_x = run * (start + stop - 1) / 2
            run_xx = (
                (stop - 1) * stop * (2 * stop - 1) - (start - 1) * start * (2 * start - 1)
            ) / 6
            count, sum_x, sum_y = count + run, sum_x + run_x, sum_y + y * run
            sum_xx, sum_yy, sum_xy = sum_xx + run_xx, sum_yy + y * y * run, sum_xy + y * run_x
            start = row.find(b"\xff", stop)
    assert count, f"{path.name} page {index + 1}: no ink"
    mean_x, mean_y = sum_x / count, sum_y / count
    xx, yy = sum_xx / count - mean_x**2, sum_yy / count - mean_y**2
    xy = sum_xy / count - mean_x * mean_y
    axis = math.degrees(math.atan2(2 * xy, xx - yy)) / 2
    return count, axis, math.hypot(xx - yy, 2 * xy) / (xx + yy), (width, height)


def _streams(page) -> tuple[list[bytes], dict[str, bytes]]:
    """Content stream bytes and raw image and form bytes of a page, as stored in the file."""
    contents = page.obj.get("/Contents")
    parts = [contents] if isinstance(contents, pikepdf.Stream) else list(contents or [])
    resources = _inherited(page.obj, "/Resources")
    objects = resources.get("/XObject", {}) if resources is not None else {}
    return [part.read_bytes() for part in parts], {
        name: item.read_raw_bytes() for name, item in objects.items()
    }


WRAPPER = re.compile(rb"q((?: -?[0-9]+(?:\.[0-9]+)?){6}) cm\s*")


def assert_deskewed(source: Path, source_index: int, path: Path, index: int, angle: float) -> None:
    """Page ``index`` of ``path`` is the source page turned clockwise by ``angle`` degrees.

    Three readings of the output file, none of which uses what the writer recorded about it.
    pikepdf: the original content streams sit unchanged between two wrapper streams, and
    every image is stored with the same bytes, so no content was lost or exchanged. The
    wrapper: it is one matrix and one restore, and the matrix turns by ``angle``, computed
    here; a mirror, a scale, a half turn on top, or extra drawing fail. PDFium: the main axis
    of the rendered ink turned by ``angle``; an unchanged or merely shifted page fails. The
    pivot of the turn is not checked here; tests/test_deskew_visible_crop.py and
    tests/test_deskew_mapping_rotation.py own it.
    """
    where = f"{path.name} page {index + 1}"
    with pikepdf.open(source) as original, pikepdf.open(path) as result:
        before, after = _streams(original.pages[source_index]), _streams(result.pages[index])
    assert after[0][1:-1] == before[0], f"{where}: the original content streams are not wrapped"
    assert after[1] == before[1], f"{where}: the image content differs from the source page"
    count, axis, strength, size = _ink(source, source_index)
    turned_count, turned_axis, turned_strength, turned_size = _ink(path, index)
    assert turned_size == size, f"{where}: the page size changed"
    assert abs(turned_count - count) <= 0.1 * count, f"{where}: ink was lost or added"
    assert min(strength, turned_strength) >= 0.05, f"{where}: the ink shows no direction"
    turn = (turned_axis - axis + 90) % 180 - 90
    assert abs(turn - angle) <= 0.75, (
        f"{where}: not deskewed by {angle} (the ink turned {turn:.2f})"
    )
    matrix = WRAPPER.fullmatch(after[0][0])
    assert matrix and after[0][-1].strip() == b"Q", f"{where}: the wrapper is more than a matrix"
    radians = math.radians(angle)
    wanted = (math.cos(radians), -math.sin(radians), math.sin(radians), math.cos(radians))
    linear = [float(value) for value in matrix.group(1).split()[:4]]
    assert all(abs(value - want) <= 1e-4 for value, want in zip(linear, wanted, strict=True)), (
        f"{where}: the wrapper {linear} is not a turn by {angle}"
    )


@dataclass(frozen=True)
class Occurrence:
    """One output page: page ``page`` (from 1) of input ``source`` (from 0), as the plan maps it."""

    source: int
    page: int
    turned: int = 0
    deskew: float = 0.0


@dataclass(frozen=True)
class Prepared:
    """A plan of one matrix operation with the pages every output has to contain.

    ``apply(output)`` applies it to the sources it was made for; ``apply(output, sources=...)``
    hands Apply other files, the way a caller could who planned for a twin of the file.
    """

    name: str
    plan: object
    files: tuple[str, ...]
    pages: tuple[tuple[Occurrence, ...], ...]
    apply: Callable[..., object]


def _counts(sources: Sequence[Path]) -> list[int]:
    """Pages per source; three for a source pikepdf cannot open.

    Such a source has to be refused by the planner before any page number matters, so the
    plan of an operation can still be requested for it.
    """
    counts = []
    for source in sources:
        try:
            with pikepdf.open(source) as pdf:
                counts.append(len(pdf.pages))
        except (pikepdf.PdfError, pikepdf.PasswordError):
            counts.append(3)
    return counts


def prepare(
    name: str, sources: Sequence[Path], *, checked: bool = True, angle: str = "3.00"
) -> Prepared:
    """Plan operation ``name`` on ``sources`` without applying it.

    ``checked=False`` builds the plan from inventories alone, the way a caller could who never
    asked the planner; Apply then has to refuse on its own what the planner would have refused.
    A deskew plan has no such builder (its check needs the input bytes), so it is always checked.
    """
    first, count = sources[0], _counts(sources)[0]
    numbers = tuple(range(1, count + 1))
    if name in ("rotate", "reorder", "exclude"):
        rotations, options = (), {}
        pages = tuple(Occurrence(0, number) for number in numbers)
        if name == "rotate":
            rotations = ((1, 90),)
            pages = (Occurrence(0, 1, 90), *pages[1:])
        elif name == "reorder":
            options = {"order": tuple(reversed(numbers))}
            pages = tuple(reversed(pages))
        else:
            options = {"order": numbers[1:], "exclusions": ((1, EXCLUSION_REASON),)}
            pages = pages[1:]
        if checked:
            plan = create_plan(first, rotations, **options)
        else:
            plan = plan_from_inventory(inspect_pdf(first), rotations, **options)

        def apply(output: Path, *, resume: bool = False, sources: Sequence[Path] | None = None):
            return apply_plan(plan, (sources or [first])[0], output, resume=resume)

        return Prepared(name, plan, ("result.pdf",), (pages,), apply)

    used = list(sources[:1])
    own = [f"1:{number}" for number in numbers]
    occurrences = [Occurrence(0, number) for number in numbers]
    schema = "layout/1"
    if name == "split":
        outputs = [own[:1], own[1:]]
        pages = (tuple(occurrences[:1]), tuple(occurrences[1:]))
    elif name == "merge":
        used = list(sources[:2])
        other = range(1, _counts(sources)[1] + 1)
        outputs = [["2:1", *own, *(f"2:{number}" for number in other if number > 1)]]
        pages = (
            (
                Occurrence(1, 1),
                *occurrences,
                *(Occurrence(1, number) for number in other if number > 1),
            ),
        )
    elif name == "copy":
        outputs = [[*own, "1:1+copy"]]
        pages = ((*occurrences, Occurrence(0, 1)),)
    elif name == "deskew":
        schema = "layout/2"
        outputs = [[f"1:1~{angle}", *own[1:]]]
        pages = ((Occurrence(0, 1, deskew=float(angle)), *occurrences[1:]),)
        checked = True
    else:
        raise AssertionError(name)
    layout = parse_layout(
        json.dumps(
            {"schema_version": schema, "outputs": [{"pages": refs} for refs in outputs]}
        ).encode()
    )
    if checked:
        plan = create_batch_plan(used, layout)
    else:
        plan = batch_plan_from_inventories([inspect_pdf(source) for source in used], layout)

    def apply_batch(output: Path, *, resume: bool = False, sources: Sequence[Path] | None = None):
        return apply_batch_plan(plan, list(sources or used)[: len(used)], output, resume=resume)

    return Prepared(name, plan, tuple(o.file_name for o in plan.outputs), pages, apply_batch)


def assert_pages(path: Path, occurrences: Sequence[Occurrence], sources: Sequence[Path]) -> None:
    """Every page of ``path`` is the source page of its occurrence: pixels, text, and geometry.

    A deskewed occurrence renders differently by design. Its text, size, rotation, and boxes
    still have to match, and ``assert_deskewed`` checks its content and its turn.
    """
    with pikepdf.open(path) as pdf:
        assert len(pdf.pages) == len(occurrences), "page count differs from the plan"
    for index, occurrence in enumerate(occurrences):
        source = sources[occurrence.source]
        expected = page_facts(source, occurrence.page - 1, turned=occurrence.turned)
        actual = page_facts(path, index)
        where = f"{path.name} page {index + 1} (input {occurrence.source + 1}:{occurrence.page})"
        if occurrence.deskew:
            assert_deskewed(source, occurrence.page - 1, path, index, occurrence.deskew)
            expected = PageFacts(actual.pixels, *_rest(expected))
        assert actual == expected, f"{where}: {actual} != {expected}"


def _rest(facts: PageFacts) -> tuple:
    return facts.text, facts.size, facts.rotation, facts.boxes, facts.user_unit


def assert_outputs(prepared: Prepared, sources: Sequence[Path], output: Path) -> None:
    """The run is complete and every output holds exactly the planned pages."""
    assert (output / "COMPLETE").exists()
    assert run_status(output).state == "complete"
    for name, occurrences in zip(prepared.files, prepared.pages, strict=True):
        assert_pages(output / name, occurrences, sources)


def removed(output: Path) -> set[tuple[str, int, str]]:
    """The recorded removals of a run as (feature, input index, output file)."""
    report = FeatureReportV5.model_validate_json((output / "features.json").read_bytes())
    return {(item.feature, item.input_index, item.output_file) for item in report.removed}


def originals(paths: Sequence[Path]) -> list[tuple[bytes, int, int]]:
    """Bytes, modification time, and inode of each file: what an untouched original keeps."""
    return [(path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_ino) for path in paths]


def assert_rejected(
    call: Callable[[], object],
    *,
    sources: Sequence[Path],
    output: Path,
    code: str = "UNSUPPORTED_FEATURE",
    mentions: str | None = None,
) -> CaptureError:
    """``call`` fails with ``code``, leaves nothing at the output path, and keeps the originals.

    The code is read through ``error_report``, the way a consumer reads it. ``output`` is the
    directory the call would have written; pass a path that does not exist before the call.
    """
    assert not os.path.lexists(output), "the output path must not exist before the call"
    before = originals(sources)
    with pytest.raises(CaptureError) as caught:
        call()
    report = error_report(caught.value)
    assert report.code == code, f"{report.code}: {report.message}"
    if mentions is not None:
        assert mentions in report.message, report.message
    assert not os.path.lexists(output), "a rejected call left an output entry"
    assert originals(sources) == before, "a rejected call changed an original"
    return caught.value


def with_annotation(pdf, number: int, annotation) -> None:
    """Append ``annotation`` (made indirect) to page ``number`` (from 1) of ``pdf``."""
    page = pdf.pages[number - 1].obj
    if "/Annots" not in page:
        page.Annots = Array()
    page.Annots.append(pdf.make_indirect(annotation))


def features_v4(source: SourceDocument, **observed) -> DocumentFeaturesV4:
    """The observation of a source without any feature, except for what is given."""
    plain = DocumentFeatures(source=source).model_dump()
    plain |= {
        "schema_version": "features/4",
        "catalog": CatalogEntries(kinds=(), unknown_entries=0),
    }
    return DocumentFeaturesV4.model_validate(plain | {"source": source} | observed)
