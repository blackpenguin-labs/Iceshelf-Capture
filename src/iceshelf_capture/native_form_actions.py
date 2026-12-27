"""Actions that reference form fields: found in sources, pruned from composed pages."""

import pikepdf

from iceshelf_capture.errors import output_invalid
from iceshelf_capture.native_features import (
    _action_children,
    _array,
    _dict,
    _TraversalLimit,
    _walk,
)

# Recursion bound of the pruning; the bounded detection walk stops at a far lower depth.
MAX_PRUNE_DEPTH = 256

# Any of these may name field dictionaries (/Fields, /T), which page copying then pulls into
# the output together with their /Kids; they are treated as form-referencing without parsing.
FORM_ACTIONS = (
    pikepdf.Name.ResetForm,
    pikepdf.Name.SubmitForm,
    pikepdf.Name.ImportData,
    pikepdf.Name.Hide,
)


def references_form(action) -> bool:
    """A form action is somewhere in the chain (raises _TraversalLimit beyond the bounds)."""
    return any(_dict(item).get("/S") in FORM_ACTIONS for item in _walk(action, _action_children))


def _triggers(owner):
    """The actions of a page or non-widget annotation: its /A and the /AA triggers."""
    owner = _dict(owner)
    if "/A" in owner:
        yield owner["/A"]
    yield from _dict(owner.get("/AA")).values()


def _annotations(page):
    return [
        a
        for a in map(_dict, _array(page.get("/Annots")))
        if a.get("/Subtype") != pikepdf.Name.Widget
    ]


def _acts(owner) -> bool:
    """A chain beyond the traversal bounds counts as form-referencing: it is then pruned
    whenever the output has a form, and kept untouched otherwise.
    """
    try:
        return any(references_form(action) for action in _triggers(owner))
    except _TraversalLimit:
        return True


def _is_link(annotation) -> bool:
    return annotation.get("/Subtype") == pikepdf.Name.Link


def has_form_actions(page) -> bool:
    """The page or an annotation other than a widget or link has a form action.

    Widgets are skipped: their own actions are part of the widget evidence. Links have
    evidence of their own (form_action_links), because composition may remove them.
    """
    return any(_acts(owner) for owner in (page, *_annotations(page)) if not _is_link(owner))


def form_action_links(page) -> tuple[int, ...]:
    """Positions among the page's links (the order of page_links) that have a form action."""
    links = [a for a in _annotations(page) if _is_link(a)]
    return tuple(position for position, link in enumerate(links) if _acts(link))


def _prune(action, seen, depth=0):
    """The action without form actions and whatever follows them; None when nothing is left.

    seen holds the indirect actions on the current chain, so a /Next cycle ends.
    """
    if depth > MAX_PRUNE_DEPTH:
        raise output_invalid("form_actions")
    if isinstance(action, pikepdf.Array):
        kept = [a for a in (_prune(item, seen, depth + 1) for item in action) if a is not None]
        return pikepdf.Array(kept) if kept else None
    if not isinstance(action, pikepdf.Dictionary):
        return action
    if action.get("/S") in FORM_ACTIONS:
        return None
    if action.objgen != (0, 0):
        if action.objgen in seen:
            return action
        seen = {*seen, action.objgen}
    if "/Next" in action:
        following = _prune(action["/Next"], seen, depth + 1)
        if following is None:
            del action["/Next"]
        else:
            action["/Next"] = following
    return action


def _cleaned(action):
    """The trigger without form actions; None drops it. A chain beyond the traversal bounds
    cannot be checked, so its whole entry goes (the detection counts it as form-referencing).
    """
    try:
        if not references_form(action):
            return action
    except _TraversalLimit:
        return None
    return _prune(action, set())


def _clean_entry(key, entries):
    kept = _cleaned(entries[key])
    if kept is None:
        del entries[key]
    else:
        entries[key] = kept


def strip_form_actions(page) -> None:
    """Remove the form-referencing actions of an output page and its non-widget annotations."""
    for owner in (page, *_annotations(page)):
        if "/A" in owner:
            _clean_entry("/A", owner)
        triggers = owner.get("/AA")
        if isinstance(triggers, pikepdf.Dictionary):
            for key in list(triggers.keys()):
                _clean_entry(key, triggers)
            if not len(triggers):
                del owner["/AA"]
