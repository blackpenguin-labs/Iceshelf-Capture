"""Worker-only outline evidence (#19b.1); never persisted, so titles stay out of reports."""

import re
from decimal import Decimal, InvalidOperation
from typing import Annotated

from pydantic import AfterValidator, Field, model_validator

from iceshelf_capture.models import Record
from iceshelf_capture.publication import canonical_json, sha256

# Per-document bounds. A batch verification carries only outline_digest per output, so the
# response size does not grow with titles (see InventoryResult.outline_digest).
MAX_OUTLINE_ENTRIES = 1024
MAX_OUTLINE_DEPTH = 32
MAX_TITLE_CHARS = 256
MAX_VIEW_NUMBER = Decimal(10) ** 9

_MODE = re.compile(r"^/[A-Za-z]{1,16}$")
_NUMBER = re.compile(r"^-?[0-9]{1,10}(?:\.[0-9]{1,4})?$")


def normalize_view(mode, params) -> tuple[str | None, ...] | None:
    """Normalize a destination tail [mode, *params] given as plain Python values.

    mode is a name string such as "/XYZ"; params are ints, Decimals, floats, or None. Numbers
    are rounded to four decimals and written as plain decimal strings, so the same view reads
    back identically after it is written. Returns None when the tail is not a plain view.
    """
    if not isinstance(mode, str) or not _MODE.match(mode) or len(params) > 4:
        return None
    view: list[str | None] = [mode]
    for value in params:
        if value is None:
            view.append(None)
            continue
        if isinstance(value, bool) or not isinstance(value, int | float | Decimal):
            return None
        try:
            number = Decimal(str(value)).quantize(Decimal("0.0001"))
        except InvalidOperation:
            return None
        if not number.is_finite() or abs(number) >= MAX_VIEW_NUMBER:
            return None
        text = format(number.normalize(), "f")
        view.append("0" if text in ("-0", "0") else text)
    return tuple(view)


def _view(view: tuple[str | None, ...]) -> tuple[str | None, ...]:
    if view and (
        not isinstance(view[0], str)
        or not _MODE.match(view[0])
        or any(v is not None and not _NUMBER.match(v) for v in view[1:])
    ):
        raise ValueError("A view is a mode name followed by plain numbers or null.")
    return view


class OutlineEntry(Record):
    """One outline item in document order (depth-first, pre-order)."""

    depth: int = Field(ge=0, lt=MAX_OUTLINE_DEPTH)
    title: str = Field(max_length=MAX_TITLE_CHARS)
    # 1-based page in the document the entry belongs to; None for a title-only item,
    # an action other than an explicit or named GoTo, or an unresolvable destination.
    target: int | None = Field(default=None, gt=0)
    open: bool = False
    # The destination tail after the page, normalized by normalize_view; ("/Fit",) when the
    # source tail is not a plain view, and () without a target.
    view: Annotated[tuple[str | None, ...], Field(max_length=5), AfterValidator(_view)] = ()
    # The item carries an action other than a plain GoTo (URI, JavaScript, Launch, a /Next
    # chain, ...). Outputs never carry one; dropping it from a kept entry is a recorded loss.
    action: bool = False
    # The item names a destination, but the name tree exceeds a traversal bound, so its target
    # is unknown. Outputs never carry one; the lost target is a recorded loss.
    unresolved: bool = False

    @model_validator(mode="after")
    def view_needs_target(self) -> "OutlineEntry":
        if (self.target is None) != (self.view == ()):
            raise ValueError("Exactly the entries with a target carry a view.")
        return self


def _well_formed(entries: tuple[OutlineEntry, ...]) -> tuple[OutlineEntry, ...]:
    previous = -1
    for entry in entries:
        if entry.depth > previous + 1:
            raise ValueError("Outline depths must start at 0 and grow by at most one.")
        previous = entry.depth
    return entries


# None means the outline could not be read within the bounds; callers then drop it whole.
Outline = Annotated[
    tuple[OutlineEntry, ...],
    Field(max_length=MAX_OUTLINE_ENTRIES),
    AfterValidator(_well_formed),
]


def outline_digest(entries: tuple[OutlineEntry, ...] | None) -> str | None:
    """A compact, order-sensitive digest of outline evidence; None for an unreadable outline."""
    if entries is None:
        return None
    return sha256(canonical_json([entry.model_dump(mode="json") for entry in entries]))
