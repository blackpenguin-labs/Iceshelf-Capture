"""Child-only checked reads of PDF values whose type a file can get wrong.

QPDF opens a file whose page entries have the wrong type, so each value is checked here
before it is used. A value that breaks these rules is a property of the input: it raises
``CaptureError`` (``INPUT_REJECTED``) and is never an internal failure of the worker.
"""

import math
from decimal import Decimal

import pikepdf

from iceshelf_capture.errors import CaptureError

INVALID_PAGE_TREE = "PDF page tree is invalid: expected page tree dictionaries."
INVALID_CONTENTS = "Page has invalid /Contents: expected a stream or an array of streams."
INVALID_BOX = "Page has an invalid MediaBox or CropBox, or a box that defaults to them."
INVALID_USER_UNIT = "Page has an invalid /UserUnit: expected a positive number."

BoxValues = tuple[float, float, float, float]


def inherited(page: pikepdf.Page, key: str):
    """The page's effective value of ``key``, or None when no page tree node sets it."""
    node = page.obj
    for _ in range(64):
        if not isinstance(node, pikepdf.Dictionary):
            raise CaptureError(INVALID_PAGE_TREE)
        if key in node:
            return node[key]
        node = node.get("/Parent")
        if node is None:
            return None
    raise CaptureError("PDF page tree exceeds the supported inheritance depth.")


def content_streams(page: pikepdf.Page) -> list[pikepdf.Stream]:
    """The page's /Contents streams as a list (a single stream becomes a one-item list)."""
    contents = page.obj.get("/Contents")
    if contents is None:
        return []
    if isinstance(contents, pikepdf.Stream):
        return [contents]
    if not isinstance(contents, pikepdf.Array):
        raise CaptureError(INVALID_CONTENTS)
    streams = list(contents)
    if not all(isinstance(stream, pikepdf.Stream) for stream in streams):
        raise CaptureError(INVALID_CONTENTS)
    return streams


def _finite(value, message: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float | Decimal):
        raise CaptureError(message)
    try:
        number = float(value)
    except OverflowError:
        raise CaptureError(message) from None
    if not math.isfinite(number):
        raise CaptureError(message)
    return number


def box_values(value) -> BoxValues:
    """The four coordinates of a page box in their written order."""
    if not isinstance(value, pikepdf.Array) or len(value) != 4:
        raise CaptureError(INVALID_BOX)
    x0, y0, x1, y1 = (_finite(item, INVALID_BOX) for item in value)
    return (x0, y0, x1, y1)


def media_box(page: pikepdf.Page) -> BoxValues:
    """Effective MediaBox in user space.

    ``page.mediabox`` also copies a shared or inherited box into the page, which rewrites rely
    on, and fails on a value it cannot copy; the type is therefore checked before it is read.
    """
    box_values(inherited(page, "/MediaBox"))
    return box_values(page.mediabox)


def crop_box(page: pikepdf.Page) -> BoxValues:
    """Effective CropBox in user space (pikepdf defaults it to the MediaBox)."""
    value = inherited(page, "/CropBox")
    if value is None:
        media_box(page)
    else:
        box_values(value)
    return box_values(page.cropbox)


def name_text(value: pikepdf.Name) -> str | None:
    """The name as text, or None for bytes that are not UTF-8 and so match no known name."""
    try:
        return str(value)
    except UnicodeDecodeError:
        return None


def entry_count(value) -> int:
    """The number of dictionary entries; a stream has no length of its own."""
    return len(value.keys()) if isinstance(value, pikepdf.Stream) else len(value)


def user_unit(value) -> float:
    number = _finite(value, INVALID_USER_UNIT)
    if number <= 0:
        raise CaptureError(INVALID_USER_UNIT)
    return number
