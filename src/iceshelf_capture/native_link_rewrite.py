"""Rewrite named-destination links into explicit arrays in composed outputs (#19b.1)."""

from decimal import Decimal

import pikepdf

from iceshelf_capture.native_features import _action_children, _dict, _walk
from iceshelf_capture.native_outline import view_of


def _explicit(resolve, value):
    """A fresh explicit array for a named destination, or None when unknown.

    The first element is a null placeholder that the caller replaces with the
    derivative page. The tail is rebuilt by value from the normalized view (name
    mode plus plain decimal numbers), so no object of the source PDF — not even an
    indirect one — is referenced by the derivative. A tail that is not a plain view
    falls back to /Fit.
    """
    resolved = resolve(value)
    if not isinstance(resolved, pikepdf.Array) or not len(resolved):
        return None
    view = view_of(resolved)
    tail = [pikepdf.Name(view[0])]
    tail.extend(None if number is None else Decimal(number) for number in view[1:])
    return pikepdf.Array([None, *tail])


def rewrite_named_destinations(annotation, resolve):
    """Rewrite every Name/String destination of a copied Link annotation in place.

    Explicit arrays are left untouched: pikepdf reuses an already imported annotation object
    for a later copy of the same source page (composition gives the copy objects of its own
    afterwards), so it is rewritten only on its first visit.
    """
    direct = annotation.get("/Dest")
    if isinstance(direct, pikepdf.Name | pikepdf.String):
        replacement = _explicit(resolve, direct)
        if replacement is not None:
            annotation["/Dest"] = replacement
    for action in _walk(annotation.get("/A"), _action_children):
        action = _dict(action)
        if action.get("/S") == pikepdf.Name.GoTo:
            target = action.get("/D")
            if isinstance(target, pikepdf.Name | pikepdf.String):
                replacement = _explicit(resolve, target)
                if replacement is not None:
                    action["/D"] = replacement
