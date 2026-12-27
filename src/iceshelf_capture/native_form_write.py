"""Rebuild the output AcroForm from the pure form plan (#19b.3)."""

from decimal import Decimal

import pikepdf
from pikepdf import Array, Dictionary, Name

from iceshelf_capture.errors import output_invalid
from iceshelf_capture.form_planning import plan_form
from iceshelf_capture.models_features import FeatureRemoval
from iceshelf_capture.native_features import _array, _dict
from iceshelf_capture.native_form import (
    MAX_PLAIN_DEPTH,
    STRUCTURE_KEYS,
    form_structure,
    partial_name,
)
from iceshelf_capture.native_form_actions import strip_form_actions
from iceshelf_capture.native_link_rewrite import rewrite_named_destinations
from iceshelf_capture.native_pdf_details import destinations, page_details


def _adopt(derivative, value):
    """A source value as a value of the derivative: indirect objects are copied foreign and
    strings and names by value, because an indirect scalar cannot be assigned across files."""
    if isinstance(value, pikepdf.String):
        return pikepdf.String(bytes(value))
    if isinstance(value, Name):
        return Name(str(value))
    if isinstance(value, Array | Dictionary | pikepdf.Stream):
        if value.is_indirect:
            return derivative.copy_foreign(value)
        if isinstance(value, Array):
            return Array([_adopt(derivative, item) for item in value])
        return Dictionary({key: _adopt(derivative, item) for key, item in value.items()})
    return value


def _plain(value, depth=0):
    """A plain field value (see plain_value) as a new direct value; never copy_foreign."""
    if depth > MAX_PLAIN_DEPTH:
        raise output_invalid("form_write")
    if isinstance(value, pikepdf.String):
        return pikepdf.String(bytes(value))
    if isinstance(value, Name):
        return Name(str(value))
    if isinstance(value, Array):
        return Array([_plain(item, depth + 1) for item in value])
    if value is None or isinstance(value, bool | int | Decimal | float):
        return value
    raise output_invalid("form_write")


def _widgets(page):
    return [a for a in _array(page.get("/Annots")) if _dict(a).get("/Subtype") == Name.Widget]


def _resources(derivative, forms):
    """The merged default resources; the planner guarantees equal definitions are equal."""
    merged = Dictionary()
    for form in forms:
        for category, group in _dict(form.get("/DR")).items():
            if not isinstance(group, Dictionary):
                if category not in merged:
                    merged[category] = _adopt(derivative, group)
                continue
            if category not in merged:
                merged[category] = Dictionary()
            for name, item in group.items():
                if name not in merged[category]:
                    merged[category][name] = _adopt(derivative, item)
    return merged


def _remove_actions(widget, evidence, resolve, derivative):
    # A widget /Dest is no kept action either; only a GoTo in /A is.
    for key in ("/AA", "/Next", "/Dest"):
        if key in widget:
            del widget[key]
    if evidence.goto is None:
        if "/A" in widget:
            del widget["/A"]
        return
    # The only kept action is an in-document GoTo, now pointing at the output page object.
    rewrite_named_destinations(widget, resolve)
    found = list(destinations(widget))
    if len(found) != 1 or not len(found[0]):
        raise output_invalid("form_write")
    found[0][0] = derivative.pages[evidence.goto - 1].obj


def _rebuilt(derivative, source, *kids):
    """A new field node with the source node's field-level keys (not structure or actions)."""
    node = derivative.make_indirect(Dictionary(T=_plain(source["/T"]), Kids=Array(kids)))
    for key, value in source.items():
        if key not in STRUCTURE_KEYS:
            node[key] = _plain(value)
    return node


def _attach(node, parent, roots):
    if "/Parent" in node:
        del node["/Parent"]
    if parent is None:
        roots.append(node)
    else:
        node["/Parent"] = parent
        parent["/Kids"].append(node)


def write_form(derivative, pdfs, mapping, output_file, resolvers, deskewed=frozenset()):
    """Rebuild the fields of the kept widgets after every page is appended.

    Source widgets map to output annotations by (output page, position among that page's
    widgets): composition may drop dead links, so positions among all annotations differ.
    Ancestors become plain /T + /Kids nodes and terminal fields carry their effective
    attributes, so none of the copied /Parent chains stays reachable. Returns the local
    removals of this output.
    """
    used = list(dict.fromkeys(i for i, _ in mapping))
    structures = {i: form_structure(pdfs[i], resolvers[i]) for i in used}
    inputs = [structures[i][0] if structures.get(i) else None for i in range(len(pdfs))]
    links = [page_details(pdf, resolvers[i])[0] if i in used else () for i, pdf in enumerate(pdfs)]
    planned = plan_form(inputs, mapping, deskewed, links)
    for page in planned.stripped_pages:
        strip_form_actions(derivative.pages[page - 1].obj)
    pages = {i: {n for j, n in mapping if j == i} for i in used}
    kept = [
        (i, terminal)
        for i in used
        for terminal in structures[i][1]
        if any(evidence.page in pages[i] for _, evidence in terminal.widgets)
    ]
    if len(kept) != len(planned.evidence.fields):
        raise output_invalid("form_write")
    places = {}
    for number, (i, n) in enumerate(mapping, 1):
        found = _widgets(derivative.pages[number - 1].obj)
        if len(found) != len(_widgets(pdfs[i].pages[n - 1].obj)):
            raise output_invalid("form_write")
        places.update({(number, position): widget for position, widget in enumerate(found)})
    claimed, nodes, roots = set(), {}, []
    for (i, terminal), field in zip(kept, planned.evidence.fields, strict=True):
        if tuple(partial_name(n["/T"]) for n in terminal.nodes) != field.path:
            raise output_invalid("form_write")
        parent = None
        for depth, source in enumerate(terminal.nodes[:-1], 1):
            node = nodes.get(field.path[:depth])
            if node is None:
                node = _rebuilt(derivative, source)
                nodes[field.path[:depth]] = node
                _attach(node, parent, roots)
            parent = node
        widgets = [places[w.page, w.position] for w in field.widgets]
        if terminal.merged:
            if len(widgets) != 1:
                raise output_invalid("form_write")
            node = widgets[0]
        else:
            node = _rebuilt(derivative, terminal.nodes[-1], *widgets)
        for key, value in terminal.effective.items():
            node[key] = _plain(value)
        for widget, evidence in zip(widgets, field.widgets, strict=True):
            _remove_actions(widget, evidence, resolvers[i], derivative)
            widget["/P"] = derivative.pages[evidence.page - 1].obj
            if not terminal.merged:
                widget["/Parent"] = node
            claimed.add((evidence.page, evidence.position))
        _attach(node, parent, roots)
    # A widget of a field that is not kept would be an orphan: composition never makes one.
    if claimed != set(places):
        raise output_invalid("form_write")
    if roots:
        form = Dictionary(Fields=Array(roots))
        if planned.evidence.need_appearances:
            form["/NeedAppearances"] = True
        resources = _resources(
            derivative, [pdfs[i].Root["/AcroForm"] for i in dict.fromkeys(i for i, _ in kept)]
        )
        if len(resources):
            form["/DR"] = resources
        derivative.Root["/AcroForm"] = form
    return tuple(
        FeatureRemoval(feature=feature, input_index=i, output_file=output_file)
        for feature, indices in (
            ("form_actions", planned.form_actions),
            ("form_fields", planned.form_fields),
        )
        for i in sorted(indices)
    )
