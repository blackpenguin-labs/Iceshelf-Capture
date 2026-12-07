"""Bounded, positional annotation evidence before qpdf normalizes pages."""

import io

import pikepdf

from iceshelf_capture.native_form_strays import MAX_NODES, MAX_TREE_DEPTH, _Unknown


def _has_annotations(page_obj) -> bool:
    """Only an absent or empty array /Annots is safe for stream-only deskew."""
    if "/Annots" not in page_obj:
        return False
    annots = page_obj.get("/Annots")
    return not isinstance(annots, pikepdf.Array) or len(annots) != 0


def annotated_pages(data: bytes, page_count: int) -> tuple[bool, ...]:
    """Bind raw leaves to normalized page positions, or reject the entire input.

    Never access .pages here: qpdf removes malformed /Annots and may copy direct
    or shared pages. Path-local identity catches cycles without deduplicating leaves.
    """
    rejected = (True,) * page_count
    try:
        with pikepdf.open(
            io.BytesIO(data), attempt_recovery=False, inherit_page_attributes=False
        ) as pdf:
            leaves = []
            visits = 0

            def walk(node, path, depth):
                nonlocal visits
                visits += 1
                if visits >= MAX_NODES or depth >= MAX_TREE_DEPTH:
                    raise _Unknown
                if not isinstance(node, pikepdf.Dictionary):
                    raise _Unknown
                identity = node.objgen if node.is_indirect else None
                if identity is not None and identity in path:
                    raise _Unknown
                if "/Kids" not in node:
                    leaves.append(_has_annotations(node))
                    if len(leaves) > page_count:
                        raise _Unknown
                    return
                kids = node.get("/Kids")
                if not isinstance(kids, pikepdf.Array):
                    raise _Unknown
                ancestors = path | {identity} if identity is not None else path
                for kid in kids:
                    walk(kid, ancestors, depth + 1)

            walk(pdf.Root.get("/Pages"), set(), 0)
            return tuple(leaves) if len(leaves) == page_count else rejected
    except (_Unknown, pikepdf.PdfError):
        return rejected
