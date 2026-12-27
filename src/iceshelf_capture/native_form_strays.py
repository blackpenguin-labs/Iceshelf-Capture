"""Output-only invariant: no stale copy of a source form, page, or catalog stays in the file."""

import pikepdf

from iceshelf_capture.native_features import MAX_FIELD_NODES, _array
from iceshelf_capture.native_form import InvalidForm, _placements

# Direct nodes visited in the whole file; reaching the bound makes the answer unknown (None).
MAX_NODES = 1 << 22
MAX_TREE_DEPTH = 64
PAGE_TYPES = (pikepdf.Name.Page, pikepdf.Name.Pages)
CONTAINERS = (pikepdf.Array, pikepdf.Dictionary, pikepdf.Stream)


class _Unknown(Exception):
    """The walk reached a bound."""


def _tree_nodes(pdf):
    """Identities of the page and page-tree node objects of the document."""
    nodes = {pdf.Root["/Pages"].objgen}
    for page in pdf.pages:
        node = page.obj
        for _ in range(MAX_TREE_DEPTH):
            nodes.add(node.objgen)
            node = node.get("/Parent")
            if not isinstance(node, pikepdf.Dictionary) or node.objgen in nodes:
                break
        else:
            raise _Unknown
    return nodes


def _field_like(node) -> bool:
    return "/FT" in node or ("/T" in node and "/Kids" in node)


def _rebuilt_tree(form):
    """Indirect identities of the nodes under /AcroForm /Fields, and the direct field nodes."""
    members, direct, stack, visits = set(), 0, list(_array(form.get("/Fields"))), 0
    while stack:
        node = stack.pop()
        visits += 1
        if visits > 4 * MAX_FIELD_NODES:
            raise _Unknown
        if not isinstance(node, pikepdf.Dictionary):
            continue
        if node.objgen != (0, 0):
            members.add(node.objgen)
        elif _field_like(node):
            direct += 1
        stack.extend(_array(node.get("/Kids")))
    return members, direct


def _stray(pdf) -> bool:
    """Check every object of the file, reachable or not, and its nested direct structure.

    Indirect references are not followed: each indirect object (streams through their
    dictionary) is visited on its own, so nothing hides behind /Resources, a stream
    dictionary, or an unreachable object.
    """
    tree, root = _tree_nodes(pdf), pdf.Root.objgen
    placements = _placements(pdf)
    form = pdf.Root.get("/AcroForm")
    members, direct_members = _rebuilt_tree(form if isinstance(form, pikepdf.Dictionary) else {})
    visits = direct = 0
    for start in (pdf.trailer, *pdf.objects):
        stack = [start]
        while stack:
            value = stack.pop()
            visits += 1
            if visits > MAX_NODES:
                raise _Unknown
            if isinstance(value, pikepdf.Array):
                children = list(value)
            elif isinstance(value, pikepdf.Dictionary | pikepdf.Stream):
                identity = value.objgen
                if value.get("/Type") in PAGE_TYPES and identity not in tree:
                    return True
                if value.get("/Type") == pikepdf.Name.Catalog and identity != root:
                    return True
                if value.get("/Subtype") == pikepdf.Name.Widget and (
                    len(placements.get(identity, ())) != 1
                ):
                    return True
                if _field_like(value):
                    if identity == (0, 0):
                        direct += 1
                    elif identity not in members:
                        return True
                children = [item for _, item in value.items()]
            else:
                continue
            stack.extend(
                item for item in children if isinstance(item, CONTAINERS) and item.objgen == (0, 0)
            )
    return direct != direct_members


def form_strays(pdf) -> bool | None:
    """True when anywhere in the file there is a widget outside exactly one page's /Annots,
    a field dictionary outside the /AcroForm /Fields tree, a /Page or /Pages outside the
    page tree, or a /Catalog other than the root. None when a bound was reached; callers must
    treat it as True.
    """
    try:
        return _stray(pdf)
    except (_Unknown, InvalidForm, ValueError, TypeError, OverflowError, pikepdf.PdfError):
        return None
