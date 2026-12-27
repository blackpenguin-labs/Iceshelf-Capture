"""Pure outline remapping (#19b.1), shared by the writing child and the verifying parent."""

from collections.abc import Sequence
from typing import NamedTuple

from iceshelf_capture.models_outline import MAX_OUTLINE_DEPTH, MAX_OUTLINE_ENTRIES, OutlineEntry

Mapping = Sequence[tuple[int, int]]


class PlannedOutline(NamedTuple):
    """origins[k] is the (input index, source entry index) that entries[k] was copied from."""

    entries: tuple[OutlineEntry, ...]
    origins: tuple[tuple[int, int], ...]
    lost: frozenset[int]


def _kept(entries, own) -> tuple[list[bool], list[bool]]:
    """An entry stays if its own target stays or any descendant stays (reverse pre-order).

    The second list tells whether a descendant stays: only such an entry can be open, since a
    PDF outline item without children carries no /Count.
    """
    below = [False] * (MAX_OUTLINE_DEPTH + 1)
    kept = [False] * len(entries)
    parent = [False] * len(entries)
    for k in range(len(entries) - 1, -1, -1):
        depth = entries[k].depth
        parent[k] = below[depth + 1]
        kept[k] = own[k] or parent[k]
        for level in range(depth + 1, MAX_OUTLINE_DEPTH + 1):
            below[level] = False
        if kept[k]:
            for level in range(depth + 1):
                below[level] = True
    return kept, parent


def plan_outline(outlines: Sequence[tuple[OutlineEntry, ...] | None], mapping: Mapping):
    """Remap source outlines onto one output.

    mapping lists (input index, 1-based source page) per output page. Inputs are appended in
    order of their first appearance; an unreadable outline (None) is skipped here and reported
    as a whole-outline removal by the caller. An entry whose page is not in this output keeps
    only its title when a descendant stays, otherwise it is dropped; repeated pages target
    their first occurrence. Actions are never planned; a kept entry that had one, or whose
    named target could not be resolved within the bounds, counts as a loss. When the combined
    outline would exceed MAX_OUTLINE_ENTRIES, the output gets no outline and every
    contributing input counts as lost. lost names the inputs that lost, detargeted, or
    stripped any entry.
    """
    first = {}
    order = []
    for page, key in enumerate(mapping, 1):
        first.setdefault(key, page)
        if key[0] not in order:
            order.append(key[0])
    entries, origins, lost = [], [], set()
    for i in order:
        source = outlines[i]
        if not source:
            continue
        targets = [None if e.target is None else first.get((i, e.target)) for e in source]
        kept, parent = _kept(source, [t is not None for t in targets])
        for k, (entry, target, stays) in enumerate(zip(source, targets, kept, strict=True)):
            if (
                not stays
                or entry.action
                or entry.unresolved
                or (target is None and entry.target is not None)
            ):
                lost.add(i)
            if stays:
                update = {
                    "target": target,
                    "open": entry.open and parent[k],
                    "view": entry.view if target is not None else (),
                    "action": False,
                    "unresolved": False,
                }
                entries.append(entry.model_copy(update=update))
                origins.append((i, k))
    if len(entries) > MAX_OUTLINE_ENTRIES:
        return PlannedOutline((), (), frozenset(i for i in order if outlines[i]))
    return PlannedOutline(tuple(entries), tuple(origins), frozenset(lost))
