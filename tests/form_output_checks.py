"""Structural audits of composed AcroForm outputs, read with pikepdf in the test process."""

import json

import pikepdf
from pikepdf import Name

from iceshelf_capture.native_form_strays import form_strays


def removed(output_dir) -> set[tuple[str, int, str]]:
    """(feature, input index, output file) of the published feature-report/5."""
    report = json.loads((output_dir / "features.json").read_bytes())
    assert report["schema_version"] == "feature-report/5"
    return {
        (r["feature"], r["input_index"], r["output_file"])
        for r in report["removed"]
        if r["feature"].startswith("form_")
    }


def field_names(pdf) -> list[str]:
    """Full names of every terminal field reachable from /AcroForm /Fields, depth first."""
    names = []

    def visit(node, prefix):
        name = prefix + str(node["/T"])
        kids = [k for k in node.get("/Kids", []) if "/T" in k]
        if kids:
            for kid in kids:
                visit(kid, name + ".")
        else:
            names.append(name)

    for root in pdf.Root.AcroForm.Fields:
        visit(root, "")
    return names


def widget(pdf, page_number, full_name):
    """The widget annotation of a page whose own or parent chain /T path is full_name."""
    for annotation in pdf.pages[page_number - 1].get("/Annots", []):
        if annotation.get("/Subtype") != Name.Widget:
            continue
        parts, node = [], annotation
        while node is not None:
            if "/T" in node:
                parts.append(str(node["/T"]))
            node = node.get("/Parent")
        if ".".join(reversed(parts)) == full_name:
            return annotation
    raise AssertionError(f"no widget {full_name} on page {page_number}")


def audit(path):
    """The output carries a rebuilt, action-free form and no stale copies of the source's."""
    with pikepdf.open(path) as pdf:
        form = pdf.Root.AcroForm
        assert set(form.keys()) <= {"/Fields", "/DR", "/NeedAppearances"}
        reachable, stack = set(), list(form.Fields)
        while stack:
            node = stack.pop()
            reachable.add(node.objgen)
            stack.extend(node.get("/Kids", []))
            if node.get("/Subtype") != Name.Widget:  # a field node, merged widgets checked below
                assert not {"/A", "/AA", "/Next"} & set(node.keys())
        for page in pdf.pages:
            for annotation in page.get("/Annots", []):
                if annotation.get("/Subtype") != Name.Widget:
                    continue
                assert annotation.objgen in reachable
                assert annotation["/P"].objgen == page.obj.objgen
                assert "/AA" not in annotation and "/Next" not in annotation
                action = annotation.get("/A")
                assert action is None or action.S == Name.GoTo
                parent = annotation.get("/Parent")
                assert parent is None or parent.objgen in reachable
        # No stale copy of a source field, widget, or page: the production invariant.
        assert form_strays(pdf) is False


def widget_name(annotation) -> str:
    parts, node = [], annotation
    while node is not None:
        if "/T" in node:
            parts.append(str(node["/T"]))
        node = node.get("/Parent")
    return ".".join(reversed(parts))


def assert_field_keys(pdf, tag=""):
    """Field-level keys of a merged field (Name), an ancestor (Address), and a separate
    terminal (Audited) survive on the rebuilt nodes; unknown keys too, actions do not."""
    found = {
        widget_name(a): a
        for page in pdf.pages
        for a in page.get("/Annots", [])
        if a.get("/Subtype") == Name.Widget
    }
    if tag + "Name" in found:
        assert str(found[tag + "Name"].TU) == "Name tip"
    if tag + "Address.Street" in found:
        ancestor = found[tag + "Address.Street"].Parent
        assert (str(ancestor.TU), str(ancestor.TM)) == ("Address tip", "addr")
        assert "/DA" not in ancestor and "/Kids" in ancestor
    if tag + "Audited" in found:
        audited = found[tag + "Audited"].Parent
        assert (str(audited.TU), str(audited.TM), list(audited.I)) == ("Audit tip", "audit", [0])
        assert audited.Custom == Name.Kept
        assert "/AA" not in audited and "/Parent" not in audited
