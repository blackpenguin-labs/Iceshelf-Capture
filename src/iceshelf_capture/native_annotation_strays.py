"""Output-only whole-file annotation membership and article-bead invariant."""

import pikepdf

from iceshelf_capture.native_annotation_references import InvalidArticle, article_pages
from iceshelf_capture.native_form_strays import CONTAINERS, MAX_NODES, _Unknown

ANNOTATION_SUBTYPES = frozenset(
    "/" + name
    for name in (
        "Text Link FreeText Line Square Circle Polygon PolyLine Highlight Underline "
        "Squiggly StrikeOut Caret Stamp Ink Popup FileAttachment Sound Movie Screen "
        "Widget PrinterMark TrapNet Watermark 3D Redact Projection RichMedia"
    ).split()
)


def _candidate(value):
    subtype = value.get("/Subtype")
    return (
        isinstance(subtype, pikepdf.Name)
        and str(subtype) in ANNOTATION_SUBTYPES
        and (value.get("/Type") == pikepdf.Name.Annot or "/Rect" in value)
    )


def _stray(pdf):
    members, direct_members, arrays = set(), 0, set()
    pages = list(pdf.pages)
    for page in pages:
        article_pages(page, pages)
        annots = page.obj.get("/Annots", pikepdf.Array())
        if not isinstance(annots, pikepdf.Array):
            raise _Unknown
        if annots.objgen != (0, 0):
            if annots.objgen in arrays:
                continue
            arrays.add(annots.objgen)
        for annot in annots:
            if isinstance(annot, pikepdf.Dictionary) and _candidate(annot):
                if annot.objgen == (0, 0):
                    direct_members += 1
                else:
                    members.add(annot.objgen)
    visits = direct = 0
    for start in (pdf.trailer, *pdf.objects):
        stack = [start]
        while stack:
            value = stack.pop()
            visits += 1
            if visits >= MAX_NODES:
                raise _Unknown
            if isinstance(value, pikepdf.Array):
                children = list(value)
            elif isinstance(value, pikepdf.Dictionary | pikepdf.Stream):
                if _candidate(value):
                    if value.objgen == (0, 0):
                        direct += 1
                    elif value.objgen not in members:
                        return True
                children = [item for _, item in value.items()]
            else:
                continue
            stack.extend(
                item for item in children if isinstance(item, CONTAINERS) and item.objgen == (0, 0)
            )
    return direct != direct_members


def annotation_strays(pdf) -> bool | None:
    """False proves annotation membership and that thread beads point to output pages."""
    try:
        return _stray(pdf)
    except InvalidArticle:
        return True
    except (_Unknown, ValueError, TypeError, OverflowError, pikepdf.PdfError):
        return None
