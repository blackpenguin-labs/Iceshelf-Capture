"""Bounded outline writing into a derivative PDF, child-only (#19b.1)."""

from collections.abc import Sequence
from decimal import Decimal

import pikepdf

from iceshelf_capture.models_outline import OutlineEntry


def _destination(derivative: pikepdf.Pdf, target: int, view) -> pikepdf.Array:
    """A fresh explicit destination array rebuilt by value; no source object is referenced."""
    page = derivative.pages[target - 1].obj
    if not view:
        return pikepdf.Array([page, pikepdf.Name.Fit])
    rest = [pikepdf.Name(view[0])]
    rest.extend(None if number is None else Decimal(number) for number in view[1:])
    return pikepdf.Array([page, *rest])


def write_outline(derivative: pikepdf.Pdf, entries: Sequence[OutlineEntry]) -> None:
    """Build a spec-conforming outline tree on derivative.Root from planned entries.

    Every targeted entry carries a normalized view; its /Dest array is rebuilt by value
    from that view (derivative page, name mode, plain decimal numbers), so nothing from
    a source PDF is ever referenced by the derivative. Closed items carry a negative
    /Count; items without children carry no /Count, so an open childless entry loses its
    open state, matching the PDF specification. Actions are never written.
    """
    root = derivative.Root
    if not entries:
        if "/Outlines" in root:
            del root["/Outlines"]
        return
    nodes = [
        derivative.make_indirect(pikepdf.Dictionary(Title=pikepdf.String(entry.title)))
        for entry in entries
    ]
    kids: list[list[int]] = [[] for _ in entries]
    parents: list[int | None] = [None] * len(entries)
    top: list[int] = []
    stack: list[int] = []
    for index, entry in enumerate(entries):
        while stack and entries[stack[-1]].depth >= entry.depth:
            stack.pop()
        limit = 0 if not stack else entries[stack[-1]].depth + 1
        if entry.depth > limit:
            raise ValueError("Outline depths must start at 0 and grow by at most one.")
        (kids[stack[-1]] if stack else top).append(index)
        parents[index] = stack[-1] if stack else None
        stack.append(index)

    def visible(index: int) -> int:
        total = 0
        for child in kids[index]:
            total += 1
            if entries[child].open:
                total += visible(child)
        return total

    counts = [visible(index) for index in range(len(entries))]
    outlines = derivative.make_indirect(pikepdf.Dictionary(Type=pikepdf.Name("/Outlines")))
    root["/Outlines"] = outlines
    for index, node in enumerate(nodes):
        parent = parents[index]
        siblings = kids[parent] if parent is not None else top
        position = siblings.index(index)
        node["/Parent"] = nodes[parent] if parent is not None else outlines
        if position:
            node["/Prev"] = nodes[siblings[position - 1]]
        if position + 1 < len(siblings):
            node["/Next"] = nodes[siblings[position + 1]]
        children = kids[index]
        if children:
            node["/First"] = nodes[children[0]]
            node["/Last"] = nodes[children[-1]]
            node["/Count"] = counts[index] if entries[index].open else -counts[index]
        if entries[index].target is not None:
            node["/Dest"] = _destination(derivative, entries[index].target, entries[index].view)
    outlines["/First"] = nodes[top[0]]
    outlines["/Last"] = nodes[top[-1]]
    outlines["/Count"] = sum(1 + (counts[t] if entries[t].open else 0) for t in top)
