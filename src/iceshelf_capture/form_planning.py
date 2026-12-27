"""Pure AcroForm projection shared by writing child and verifying parent."""

from collections import Counter
from typing import NamedTuple

from iceshelf_capture.errors import CaptureError
from iceshelf_capture.models_form import FormEvidence, LinkAction


class PlannedForm(NamedTuple):
    evidence: FormEvidence
    # Input indices with a field or widget action, a /CO, or a GoTo target removed in this
    # output. A form action that goes with its dead link is part of that dead_links removal.
    form_actions: frozenset[int]
    # Input indices with terminal fields that have no widget on this output's pages.
    form_fields: frozenset[int]
    # Output page numbers whose form-referencing page and annotation actions are removed.
    stripped_pages: frozenset[int] = frozenset()


def _label(index):
    return f"input {index + 1}"


# The PDF resource categories; any other /DR key is document-derived and never echoed.
_CATEGORIES = frozenset(
    ("/ExtGState", "/ColorSpace", "/Pattern", "/Shading", "/XObject", "/Font", "/ProcSet")
    + ("/Properties",)
)


def _category(category):
    return category if category in _CATEGORIES else "(other)"


def _kept_widgets(field, pages, first, i):
    """The field's widgets on this output's pages, in output page then page position order."""
    kept = [w for w in field.widgets if w.page in pages]
    # Radio buttons and check boxes are never split: /Opt is index-aligned with /Kids.
    if field.field_type == "Btn" and kept and len(kept) != len(field.widgets):
        raise CaptureError(
            f"A check box or radio button group of {_label(i)} has widgets on pages that are "
            "not in this output; such groups cannot be split.",
            code="UNSUPPORTED_FEATURE",
        )
    moved = [
        w.model_copy(
            update={
                "page": first[i, w.page],
                "goto": first.get((i, w.goto)) if w.goto is not None else None,
                "actions": False,
            }
        )
        for w in kept
    ]
    ordered = sorted(moved, key=lambda w: (w.page, w.position))
    if field.field_type == "Btn" and field.options_digest is not None and ordered != moved:
        raise CaptureError(
            f"A radio button group of {_label(i)} would change its widget order in this "
            "output, which would misalign its options.",
            code="UNSUPPORTED_FEATURE",
        )
    return tuple(ordered), any(
        w.actions or (w.goto is not None and (i, w.goto) not in first) for w in kept
    )


def deskew_pages(pages):
    """The (input index, source page) pairs deskewed in one resolved batch output."""
    return frozenset(
        (item.input_index, item.source.page_number) for item in pages if item.deskew_degrees
    )


def plan_batch_forms(resolved, forms):
    """The plan-aware form gate for every output of a validated batch plan (result discarded)."""
    for pages in resolved:
        mapping = tuple((item.input_index, item.source.page_number) for item in pages)
        plan_form(forms, mapping, deskew_pages(pages))


def _surviving_link_actions(source, links, n, i, first):
    """New positions of page n's links with a form action, among the links the output keeps.

    links is the source's page_links evidence; None (planning gates, which discard the
    projection) keeps every link. The rule is the one of composition and expected_links: a
    link goes when any of its targets is not in the output.
    """
    acting = {link.position for link in source.link_actions if link.page == n}
    if links is None or not acting:
        return tuple(sorted(acting))
    kept = [
        k for k, group in enumerate(links[n - 1]) if all((i, target) in first for target in group)
    ]
    return tuple(new for new, k in enumerate(kept) if k in acting)


def plan_form(inputs, mapping, deskew_pages=frozenset(), links=None):
    """Expected output form evidence and per-input removals, or a user-facing CaptureError.

    inputs holds the FormEvidence (None: unreadable) per input index, mapping the ordered
    (input index, source page) of one output, and deskew_pages the (input index, source page)
    pairs deskewed in it.
    links holds the page_links evidence per input index; without it no link counts as dead,
    which only a caller that discards the projection may do. Kept fields are the terminal
    fields with a widget on the output's pages, in input-first-appearance then source field
    order.
    """
    order = list(dict.fromkeys(i for i, _ in mapping))
    for i in order:
        if inputs[i] is None:
            raise CaptureError(
                f"The form fields of {_label(i)} are malformed, ambiguous, or exceed the "
                "supported bounds.",
                code="UNSUPPORTED_FEATURE",
            )
    first = {}
    for page, key in enumerate(mapping, 1):
        first.setdefault(key, page)
    uses = Counter(mapping)
    widget_pages = {i: {w.page for f in inputs[i].fields for w in f.widgets} for i in order}
    for i, n in sorted(set(mapping)):
        if n not in widget_pages[i]:
            continue
        if uses[i, n] > 1:
            raise CaptureError(
                f"Page {n} of {_label(i)} has form fields and is used more than once in one "
                "output; repeated pages with form fields are not supported.",
                code="UNSUPPORTED_FEATURE",
            )
        if (i, n) in deskew_pages:
            raise CaptureError(
                f"Page {n} of {_label(i)} has form fields and cannot be deskewed.",
                code="UNSUPPORTED_FEATURE",
            )
    fields, roots, resources = [], {}, {}
    actions, lost, appearances = set(), set(), {}
    for i in order:
        source = inputs[i]
        pages = {n for j, n in mapping if j == i}
        kept = []
        for field in source.fields:
            widgets, removed = _kept_widgets(field, pages, first, i)
            if not widgets:
                lost.add(i)
                continue
            if field.actions or removed:
                actions.add(i)
            kept.append(field.model_copy(update={"actions": False, "widgets": widgets}))
        if not kept:
            continue
        if source.calculation_order:
            actions.add(i)
        for field in kept:
            owner = roots.setdefault(field.path[0], i)
            if owner != i:
                raise CaptureError(
                    f"{_label(owner).capitalize()} and {_label(i)} contain form fields with "
                    "the same name; merging colliding field names is not supported.",
                    code="UNSUPPORTED_FEATURE",
                )
        appearances[i] = source.need_appearances
        for resource in source.resources:
            known = resources.setdefault((resource.category, resource.name), (i, resource))
            if known[1].digest != resource.digest:
                raise CaptureError(
                    f"{_label(known[0]).capitalize()} and {_label(i)} define the same default "
                    f"form resource of category {_category(resource.category)} differently.",
                    code="UNSUPPORTED_FEATURE",
                )
        fields.extend(kept)
    plain = {category for category, name in resources if not name}
    if any(name and category in plain for category, name in resources):
        raise CaptureError(
            "Inputs with form fields define a default form resource category both as a "
            "dictionary and as a single value; they cannot be merged.",
            code="UNSUPPORTED_FEATURE",
        )
    if len(set(appearances.values())) > 1:
        raise CaptureError(
            "Inputs with form fields disagree on whether viewers regenerate field appearances "
            "(NeedAppearances); they cannot be merged.",
            code="UNSUPPORTED_FEATURE",
        )
    # Such actions name field dictionaries, which copying a page would pull in with their
    # widgets: they go for an input with a form and for any input when the output has one.
    stripped, remaining, remaining_links = set(), [], []
    named = {i: frozenset(inputs[i].page_actions) for i in order}
    for page, (i, n) in enumerate(mapping, 1):
        acting = _surviving_link_actions(inputs[i], links and links[i], n, i, first)
        if n not in named[i] and not acting:
            continue
        if fields or inputs[i].fields:
            stripped.add(page)
            actions.add(i)
            continue
        if n in named[i]:
            remaining.append(page)
        remaining_links.extend(LinkAction(page=page, position=k) for k in acting)
    outside = {"page_actions": tuple(remaining), "link_actions": tuple(remaining_links)}
    evidence = FormEvidence(**outside)
    if fields:
        evidence = FormEvidence(
            fields=tuple(fields),
            need_appearances=any(appearances.values()),
            resources=tuple(resources[key][1] for key in sorted(resources)),
            **outside,
        )
    return PlannedForm(evidence, frozenset(actions), frozenset(lost), frozenset(stripped))
