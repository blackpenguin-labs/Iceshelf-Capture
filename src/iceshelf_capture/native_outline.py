"""Bounded named-destination resolution and outline evidence, child-only (#19b.1)."""

from decimal import Decimal

import pikepdf

from iceshelf_capture.models_outline import (
    MAX_OUTLINE_DEPTH,
    MAX_OUTLINE_ENTRIES,
    MAX_TITLE_CHARS,
    OutlineEntry,
    normalize_view,
)
from iceshelf_capture.native_features import (
    MAX_GRAPH_NODES,
    _array,
    _dict,
    _TraversalLimit,
    _walk,
)
from iceshelf_capture.native_page_values import entry_count, name_text

# Total name-pair budget across the whole /Dests dictionary and /Names /Dests tree.
MAX_NAME_PAIRS = 4 * MAX_GRAPH_NODES
# Longer name-tree keys are ignored, so a name using one cannot resolve (dead link).
MAX_KEY_BYTES = 4096
# A destination is [page, mode, up to four parameters]; longer tails are never walked.
MAX_DESTINATION_LENGTH = 6


def _tree_children(node):
    yield from _array(_dict(node).get("/Kids"))


def _explicit(value):
    """A destination value is an explicit array or a dictionary carrying one in /D."""
    if isinstance(value, pikepdf.Dictionary):
        value = value.get("/D")
    return value if isinstance(value, pikepdf.Array) else None


def destination_resolver(pdf):
    """Return resolve(value) -> explicit destination array or None.

    Names come from the legacy /Dests dictionary (Name keys) and the /Names /Dests name tree
    (String keys). Both are read once and bounded: an indirect /Names array is scanned only
    once (by objgen), at most MAX_NAME_PAIRS name pairs are scanned across the whole tree
    (legacy entries count too, and the budget is checked before each key is converted), and
    an oversized or cyclic tree makes every named lookup raise _TraversalLimit so callers
    treat the link conservatively. So does a name longer than MAX_KEY_BYTES.
    """
    root = pdf.Root
    names, strings, limited = {}, {}, False
    # A shared indirect string is converted once, however often keys or links reference it.
    converted = {}

    def key_bytes(value):
        identity = value.objgen
        if identity in converted:
            return converted[identity]
        raw = bytes(value)
        raw = raw if len(raw) <= MAX_KEY_BYTES else None
        if identity != (0, 0):
            converted[identity] = raw
        return raw

    budget = MAX_NAME_PAIRS
    counted = set()
    legacy = _dict(root.get("/Dests"))
    try:
        if entry_count(legacy) > MAX_GRAPH_NODES:
            raise _TraversalLimit
        for key, value in legacy.items():
            budget -= 1
            if budget < 0:
                raise _TraversalLimit
            names[key] = value
        for node in _walk(_dict(_dict(root.get("/Names")).get("/Dests")), _tree_children):
            pairs = _array(_dict(node).get("/Names"))
            if not len(pairs):
                continue
            identity = pairs.objgen
            if identity != (0, 0):
                if identity in counted:
                    continue
                counted.add(identity)
            if len(pairs) > 2 * MAX_GRAPH_NODES:
                raise _TraversalLimit
            for index in range(0, len(pairs) - 1, 2):
                budget -= 1
                if budget < 0:
                    raise _TraversalLimit
                key = pairs[index]
                if isinstance(key, pikepdf.String):
                    raw = key_bytes(key)
                    if raw is not None:
                        strings.setdefault(raw, pairs[index + 1])
    except _TraversalLimit:
        limited = True

    def resolve(value):
        if isinstance(value, pikepdf.Array):
            return value
        if not isinstance(value, pikepdf.Name | pikepdf.String):
            return None
        if limited:
            raise _TraversalLimit
        if isinstance(value, pikepdf.Name):
            found = names.get(name_text(value))
        else:
            raw = key_bytes(value)
            if raw is None:
                raise _TraversalLimit  # keys of this length are never indexed
            found = strings.get(raw)
        return _explicit(found)

    return resolve


def pdf_view(array):
    """The plain Python values of a resolved destination tail [mode, *params].

    A pikepdf.Name becomes str(value), an int stays an int, a real becomes
    Decimal(str(value)), and null becomes None; each element may be an indirect
    object (pikepdf dereferences it on access). Returns None when the array is longer
    than a destination can be (checked before any element is read) or any element is
    not one of those plain values, so the caller falls back to /Fit.
    """
    if len(array) > MAX_DESTINATION_LENGTH:
        return None
    values = []
    for value in array[1:]:
        if value is None:
            values.append(None)
        elif isinstance(value, pikepdf.Name):
            text = name_text(value)
            if text is None:
                return None
            values.append(text)
        elif isinstance(value, int) and not isinstance(value, bool):
            values.append(int(value))
        elif isinstance(value, float | Decimal):
            values.append(Decimal(str(value)))
        else:
            return None
    return tuple(values)


def view_of(array):
    """The normalized view of a resolved explicit destination array; ("/Fit",) fallback.

    The first tail element is the mode and the rest are parameters. An empty tail, a
    first element that is not a name, or a tail that normalize_view rejects (too many
    or non-plain parameters) all fall back to a plain /Fit.
    """
    tail = pdf_view(array)
    if not tail or not isinstance(tail[0], str):
        return ("/Fit",)
    view = normalize_view(tail[0], tail[1:])
    return view if view is not None else ("/Fit",)


def _item_destination(item, resolve):
    """(the resolved explicit destination array of one outline item or None, unresolved).

    unresolved means that the item names a destination which the bounded name lookup could
    not decide: its target is unknown, not absent.
    """
    value = item.get("/Dest")
    if not isinstance(value, pikepdf.Array | pikepdf.Name | pikepdf.String):
        # Only a direct GoTo action counts; /Next action chains are never followed.
        action = item.get("/A")
        if not isinstance(action, pikepdf.Dictionary) or action.get("/S") != pikepdf.Name.GoTo:
            return None, False
        value = action.get("/D")
        if not isinstance(value, pikepdf.Array | pikepdf.Name | pikepdf.String):
            return None, False
    try:
        return resolve(value), False
    except _TraversalLimit:
        return None, True


def _item_action(item) -> bool:
    """True when the item's /A is anything but a plain GoTo action without /Next."""
    action = item.get("/A")
    if not isinstance(action, pikepdf.Dictionary):
        return action is not None
    return action.get("/S") != pikepdf.Name.GoTo or "/Next" in action


def _is_open(item) -> bool:
    count = item.get("/Count")
    # A PDF boolean is an int subclass; only true integers count.
    return isinstance(count, int) and not isinstance(count, bool) and count > 0


def outline_items(pdf, resolve):
    """Walk /Root /Outlines depth-first in pre-order within the outline bounds.

    Returns one OutlineEntry per item, or None when the outline exceeds a bound, is
    cyclic, or is malformed: fail closed. An entry with a resolvable in-document
    target carries its normalized view; an /A other than a plain GoTo (or a GoTo
    with a /Next chain) sets action=True, and such items stay title-only.
    """
    root = _dict(pdf.Root.get("/Outlines"))
    if "/First" not in root:
        return ()
    # Local index: native_pdf_details imports this module for named-link resolution.
    indices = {page.obj.objgen: n for n, page in enumerate(pdf.pages, 1)}
    visited = set()
    collected = []
    stack = [(root["/First"], 0)]
    while stack:
        item, depth = stack.pop()
        if not isinstance(item, pikepdf.Dictionary) or depth >= MAX_OUTLINE_DEPTH:
            return None
        identity = item.objgen
        if identity != (0, 0):
            if identity in visited:
                return None
            visited.add(identity)
        if len(collected) >= MAX_OUTLINE_ENTRIES:
            return None
        title = item.get("/Title")
        title = str(title) if isinstance(title, pikepdf.String) else ""
        if len(title) > MAX_TITLE_CHARS:
            return None
        target, view = None, ()
        found, unresolved = _item_destination(item, resolve)
        if (
            isinstance(found, pikepdf.Array)
            and len(found)
            and isinstance(found[0], pikepdf.Dictionary)
        ):
            number = indices.get(found[0].objgen)
            if number is not None:
                target, view = number, view_of(found)
        collected.append(
            OutlineEntry(
                depth=depth,
                title=title,
                target=target,
                open=_is_open(item),
                view=view,
                action=_item_action(item),
                unresolved=unresolved,
            )
        )
        if "/Next" in item:
            stack.append((item["/Next"], depth))
        if "/First" in item:
            stack.append((item["/First"], depth + 1))
    return tuple(collected)


def outline_entries(pdf, resolve=None):
    """The outline entries of pdf, or None when the outline is not readable."""
    return outline_items(pdf, destination_resolver(pdf) if resolve is None else resolve)
