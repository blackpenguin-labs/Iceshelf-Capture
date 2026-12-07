"""Child-only bounded page geometry and explicit-link evidence."""

import pikepdf

from iceshelf_capture.errors import CaptureError
from iceshelf_capture.models_worker_features import PageGeometry
from iceshelf_capture.native_features import (
    _action_children,
    _array,
    _dict,
    _TraversalLimit,
    _walk,
)
from iceshelf_capture.native_outline import destination_resolver

BOX_KEYS = ("/MediaBox", "/CropBox", "/BleedBox", "/TrimBox", "/ArtBox")


def inherited(page, key):
    node = page.obj
    for _ in range(64):
        if key in node:
            return node[key]
        node = node.get("/Parent")
        if node is None:
            return None
    raise CaptureError("PDF page tree exceeds the supported inheritance depth.")


def geometry(page) -> PageGeometry:
    media = tuple(float(v) for v in inherited(page, "/MediaBox"))
    crop = inherited(page, "/CropBox")
    crop = media if crop is None else tuple(float(v) for v in crop)
    boxes = [media, crop]
    for key in BOX_KEYS[2:]:
        value = inherited(page, key)
        boxes.append(crop if value is None else tuple(float(v) for v in value))
    unit = inherited(page, "/UserUnit")
    return PageGeometry(
        media_box=boxes[0],
        crop_box=boxes[1],
        bleed_box=boxes[2],
        trim_box=boxes[3],
        art_box=boxes[4],
        user_unit=1.0 if unit is None else float(unit),
    )


def preserve_geometry(source, output):
    before, after = geometry(source), geometry(output)
    # Only materialize attributes whose effective values were lost on page import.
    for key, field in zip(
        BOX_KEYS, ("media_box", "crop_box", "bleed_box", "trim_box", "art_box"), strict=True
    ):
        if getattr(before, field) != getattr(after, field):
            output.obj[key] = pikepdf.Array(getattr(before, field))
    if before.user_unit != after.user_unit:
        output.obj["/UserUnit"] = before.user_unit


def destinations(annotation, resolve=None):
    """Yield every explicit array in one Link annotation, resolving names when asked.

    Without resolve, named destinations are skipped. With resolve, a Name/String
    /Dest or GoTo /D yields the resolved explicit array, or an empty placeholder
    when the name is unknown, so link_targets reports a None target for it.
    """
    direct = annotation.get("/Dest")
    if isinstance(direct, pikepdf.Array):
        yield direct
    elif resolve is not None and isinstance(direct, pikepdf.Name | pikepdf.String):
        yield _named(resolve, direct)
    for action in _walk(annotation.get("/A"), _action_children):
        action = _dict(action)
        if action.get("/S") == pikepdf.Name.GoTo:
            target = action.get("/D")
            if isinstance(target, pikepdf.Array):
                yield target
            elif resolve is not None and isinstance(target, pikepdf.Name | pikepdf.String):
                yield _named(resolve, target)


def _named(resolve, value):
    """The resolved explicit array, or an empty placeholder for an unknown name."""
    try:
        resolved = resolve(value)
    except _TraversalLimit:
        return pikepdf.Array()
    return resolved if isinstance(resolved, pikepdf.Array) else pikepdf.Array()


def page_index(pdf):
    return {page.obj.objgen: n for n, page in enumerate(pdf.pages, 1)}


def link_targets(annotation, indices, resolve=None):
    try:
        return tuple(
            indices.get(dest[0].objgen)
            if len(dest) and isinstance(dest[0], pikepdf.Dictionary)
            else None
            for dest in destinations(annotation, resolve)
        )
    except _TraversalLimit:
        return (None,)


def page_details(pdf, resolve=None):
    """Per-page link targets, structure-tag pages, and dead-link pages.

    Builds one bounded named-destination resolver when none is given; callers that
    already have one pass it in so a PDF is resolved only once.
    """
    indices = page_index(pdf)
    resolve = destination_resolver(pdf) if resolve is None else resolve
    links, struct_pages, dead_pages = [], [], []
    for number, page in enumerate(pdf.pages, 1):
        annotations = tuple(_dict(a) for a in _array(page.obj.get("/Annots")))
        if any(
            "/StructParents" in obj or "/StructParent" in obj for obj in (page.obj, *annotations)
        ):
            struct_pages.append(number)
        targets = tuple(
            link_targets(a, indices, resolve)
            for a in annotations
            if a.get("/Subtype") == pikepdf.Name.Link
        )
        if any(None in group for group in targets):
            dead_pages.append(number)
        links.append(targets)
    return tuple(links), tuple(struct_pages), tuple(dead_pages)
