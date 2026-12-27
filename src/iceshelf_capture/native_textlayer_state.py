"""Child-only incoming-state precondition and independent character placement."""

import math
from pathlib import Path

import pikepdf

from iceshelf_capture.artifact_store import _read
from iceshelf_capture.errors import output_invalid
from iceshelf_capture.native_ops import _open
from iceshelf_capture.textlayer_stream import FONT_NAME
from iceshelf_capture.worker_protocol import Engine

# Matches of one line text on a page; bounds the search over repeated short texts.
MAX_OCCURRENCES = 4096


def balanced(page):
    """Parse the concatenated program, including inline images, under worker limits.

    The instruction cap bounds traversal; process memory/CPU/wall limits also bound
    decompression and pikepdf's parsing (which materializes the instruction list).
    """
    depth, text = 0, False
    for count, instruction in enumerate(pikepdf.parse_content_stream(page), 1):
        if count > 100000:
            raise output_invalid("textlayer_page_state")
        op = str(instruction.operator)
        if op == "q":
            depth += 1
        elif op == "Q":
            depth -= 1
            if depth < 0:
                return False
        elif op == "BT":
            if text:
                return False
            text = True
        elif op == "ET":
            if not text:
                return False
            text = False
    return depth == 0 and not text


def page_state(page):
    """Why Apply could not add the text layer to this page as it is, or None."""
    if not balanced(page):
        return "unbalanced_graphics_state"
    return "reserved_font_resource" if font_name_taken(page) else None


def font_name_taken(page):
    """The page already has a font resource under the name of the text layer's font."""
    resources = page.obj.get("/Resources", pikepdf.Dictionary())
    return FONT_NAME in resources.get("/Font", pikepdf.Dictionary())


def inventory_state(request):
    data = _read(Path(request.input_path), request.limits.file_size_bytes)
    with _open(data) as pdf:
        return Engine(
            name="textlayer-state",
            version="1",
            parameters={
                str(i): reason
                for i, p in enumerate(pdf.pages, 1)
                if (reason := page_state(p)) is not None
            },
        )


def placement_error(textpage, planned):
    """Maximum outward character-box distance from planned user-space quads (pt).

    PDFium char boxes are unrotated user-space axis-aligned rectangles. Project
    their corners against each directed quad edge; whitespace has no glyph box.
    Missing exact line matches fail closed rather than guessing associations.
    PDFium may order characters differently from the content stream (for example
    on rotated pages), and a line text can repeat or occur inside another line, so
    each line takes the unused occurrence of its text that fits its quad best.
    """
    mx0, _, _, my1 = planned.media_box
    maximum = 0.0
    used = set()
    for line in planned.lines:
        quad = [(mx0 + x, my1 - y) for x, y in line.polygon]
        area = sum(
            a[0] * b[1] - b[0] * a[1] for a, b in zip(quad, quad[1:] + quad[:1], strict=True)
        )
        sign = 1 if area > 0 else -1
        candidates = [
            (_quad_error(textpage, quad, sign, start, count), start)
            for start, count in _occurrences(textpage, line.text)
            if start not in used
        ]
        if not candidates:
            raise output_invalid("textlayer_placement")
        error, start = min(candidates)
        used.add(start)
        height = math.dist(quad[0], quad[3])
        if not math.isfinite(error) or error > max(2.0, 0.1 * height):
            raise output_invalid("textlayer_placement")
        maximum = max(maximum, error)
    return maximum


def _occurrences(textpage, text):
    """Every match of ``text`` on the page; too many matches fail closed."""
    search = textpage.search(text, match_case=True)
    try:
        found = []
        while (match := search.get_next()) is not None:
            if len(found) == MAX_OCCURRENCES:
                raise output_invalid("textlayer_placement")
            found.append(match)
        return found
    finally:
        search.close()


def _quad_error(textpage, quad, sign, start, count):
    error = 0.0
    for i in range(start, start + count):
        if textpage.get_text_range(i, 1).isspace():
            continue
        left, bottom, right, top = textpage.get_charbox(i)
        for x, y in ((left, bottom), (left, top), (right, bottom), (right, top)):
            for a, b in zip(quad, quad[1:] + quad[:1], strict=True):
                dx, dy = b[0] - a[0], b[1] - a[1]
                length = math.hypot(dx, dy)
                if length == 0:
                    raise output_invalid("textlayer_placement")
                error = max(error, -sign * (dx * (y - a[1]) - dy * (x - a[0])) / length)
    return error
