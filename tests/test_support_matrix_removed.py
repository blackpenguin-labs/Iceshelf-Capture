"""Catalog features under every operation of the support matrix (#19).

Rotation only keeps the catalog. Every other operation builds new documents: what the matrix
lists as removed is absent and recorded in features.json, per output file and contributing
input. Every case also checks the pages themselves through ``assert_outputs``.
"""

import json

import pikepdf
import pytest
from pikepdf import Array, Dictionary, Name, String

from iceshelf_capture.errors import IsolationError
from tests.feature_helpers import XMP_CONTENT
from tests.support_matrix_helpers import (
    OPERATIONS,
    assert_outputs,
    identity_pdf,
    originals,
    prepare,
    removed,
    scan_pdf,
    with_annotation,
)

RECORDED = {
    "structure_tree": ("/StructTreeRoot", "/MarkInfo"),
    "embedded_files": ("/AF",),
    "javascript": ("/AA",),
    "open_action": ("/OpenAction",),
    "page_labels": ("/PageLabels",),
    "output_intents": ("/OutputIntents",),
    "metadata": (),
}
# A composition transfers nothing of a source catalog but the outline, the layers, and the
# form. These entries have explicit categories or contribute to the unknown-entry count.
CATALOG_ENTRIES = (
    "/Lang",
    "/PageMode",
    "/PageLayout",
    "/ViewerPreferences",
    "/URI",
    "/Threads",
    "/PieceInfo",
)


def _script():
    return Dictionary(S=Name.JavaScript, JS=String("void(0)"))


def catalog_features(pdf):
    """Every catalog feature of the matrix in one document.

    Some record names cover two entries (attachments and ``/AF``, the JavaScript name tree
    and ``/AA``, the structure tree and ``MarkInfo``). That each entry alone is detected and
    recorded is the job of the single variants in tests/test_feature_removal.py.
    """
    root = pdf.Root
    root.StructTreeRoot, root.MarkInfo = Dictionary(), Dictionary(Marked=True)
    root.Names = Dictionary(EmbeddedFiles=Dictionary(), JavaScript=Dictionary())
    root.AF = Array()
    root.OpenAction, root.AA = _script(), Dictionary(WC=_script())
    root.PageLabels, root.OutputIntents = Dictionary(), Array([Dictionary()])
    pdf.docinfo.Title = "synthetic"
    root.Lang, root.PageMode = String("en-US"), Name.UseOutlines
    root.PageLayout, root.ViewerPreferences = Name.TwoColumnLeft, Dictionary(HideToolbar=True)
    root.URI = Dictionary(Base=String("https://example.invalid/"))
    root.Threads, root.PieceInfo = Array(), Dictionary(Synthetic=Dictionary())


def pdfa_claim(pdf):
    pdf.Root.Metadata = pdf.make_stream(XMP_CONTENT["pdfa_attribute"])


def pdfa_claim_and_info(pdf):
    pdfa_claim(pdf)
    pdf.docinfo.Title = "synthetic"


def catalog_action_without_script(pdf):
    # Its own type is URI; the script in its /Next chain does not make it a JavaScript action.
    link = Dictionary(S=Name.URI, URI=String("https://example.invalid/"), Next=_script())
    pdf.Root.AA = Dictionary(WC=link)


UNCOUNTED = {
    "mark info without a mark": lambda pdf: setattr(pdf.Root, "MarkInfo", Dictionary(Marked=False)),
    "empty output intents": lambda pdf: setattr(pdf.Root, "OutputIntents", Array()),
    "outline without entries": lambda pdf: setattr(pdf.Root, "Outlines", Dictionary()),
    "other name tree": lambda pdf: setattr(pdf.Root, "Names", Dictionary(AP=Dictionary())),
}
UNCOUNTED_KEYS = ("/MarkInfo", "/OutputIntents", "/Outlines", "/Names")


def page_with_its_own_metadata(pdf):
    pdf.pages[0].obj.Metadata = pdf.make_stream(b"<synthetic/>")


def tagged_first_page(pdf):
    pdf.pages[0].obj.StructParents = 4


def scripted_first_page(pdf):
    pdf.pages[0].obj.AA = Dictionary(O=_script())


def run(tmp_path, operation, change):
    """Apply ``operation`` to a source with the feature; a merge carries it in its second input."""
    if operation == "merge":
        sources = [
            identity_pdf(tmp_path / "first.pdf", label="FIRST"),
            identity_pdf(tmp_path / "second.pdf", label="SECOND", change=change),
        ]
    else:
        build = scan_pdf if operation == "deskew" else identity_pdf
        sources = [build(tmp_path / "source.pdf", change=change)]
    before = originals(sources)
    prepared = prepare(operation, sources)
    output = tmp_path / "run"
    prepared.apply(output)
    assert_outputs(prepared, sources, output)
    assert originals(sources) == before
    return prepared, output, int(operation == "merge")


def carrying(prepared, source, page):
    """Per output file, whether each of its pages is page ``page`` of input ``source``."""
    return {
        name: [(item.source, item.page) == (source, page) for item in pages]
        for name, pages in zip(prepared.files, prepared.pages, strict=True)
    }


def losses(output):
    return json.loads((output / "features.json").read_bytes())["catalog_losses"]


@pytest.mark.parametrize("operation", OPERATIONS)
def test_catalog_features_are_kept_by_rotation_and_removed_with_a_record_otherwise(
    tmp_path, operation
):
    prepared, output, source = run(tmp_path, operation, catalog_features)
    kept = operation == "rotate"
    with pikepdf.Pdf.new() as reference:
        reference.add_blank_page()
        catalog_features(reference)
        wanted = {key: value.unparse(resolved=True) for key, value in reference.Root.items()}
    expected = (
        set() if kept else {(name, source, file) for name in RECORDED for file in prepared.files}
    )
    assert removed(output) == expected
    assert losses(output) == (
        []
        if kept
        else [
            {
                "input_index": source,
                "output_file": name,
                "unknown_entries": 2,
                "kinds": ["language", "page_layout", "page_mode", "uri_base", "viewer_preferences"],
            }
            for name in prepared.files
        ]
    )
    for name in prepared.files:
        with pikepdf.open(output / name) as pdf:
            for key in (*(key for keys in RECORDED.values() for key in keys), *CATALOG_ENTRIES):
                assert (key in pdf.Root) == kept, key
                if kept:
                    assert pdf.Root[key].unparse(resolved=True) == wanted[key], key
            assert ("/Names" in pdf.Root) == kept
            if kept:
                assert pdf.Root.Names.unparse(resolved=True) == wanted["/Names"]
                assert str(pdf.docinfo["/Title"]) == "synthetic"
            else:
                assert "/Title" not in pdf.docinfo


@pytest.mark.parametrize("operation", OPERATIONS)
def test_a_pdfa_claim_is_removed_with_a_record_by_every_operation(tmp_path, operation):
    prepared, output, source = run(tmp_path, operation, pdfa_claim)
    assert removed(output) == {
        (name, source, file) for name in ("metadata", "pdfa_claim") for file in prepared.files
    }
    for name in prepared.files:
        with pikepdf.open(output / name) as pdf:
            assert "/Metadata" not in pdf.Root


@pytest.mark.parametrize("operation", OPERATIONS)
def test_page_tagging_is_recorded_for_the_outputs_that_hold_the_page(tmp_path, operation):
    prepared, output, source = run(tmp_path, operation, tagged_first_page)
    holders = carrying(prepared, source, 1)
    kept = operation == "rotate"
    expected = {("structure_tree", source, name) for name, held in holders.items() if any(held)}
    assert removed(output) == (set() if kept else expected)
    for name, held in holders.items():
        with pikepdf.open(output / name) as pdf:
            tagged = [page.obj.get("/StructParents") for page in pdf.pages]
            assert tagged == [4 if kept and holds else None for holds in held]


@pytest.mark.parametrize("operation", OPERATIONS)
def test_a_page_action_stays_with_its_page_and_is_not_recorded(tmp_path, operation):
    """Removing document JavaScript is no sanitization: a script on a page travels with it."""
    prepared, output, source = run(tmp_path, operation, scripted_first_page)
    script = Dictionary(O=_script()).unparse(resolved=True)
    assert removed(output) == set()
    for name, held in carrying(prepared, source, 1).items():
        with pikepdf.open(output / name) as pdf:
            assert ["/AA" in page.obj for page in pdf.pages] == held
            for page in pdf.pages:
                if "/AA" in page.obj:
                    assert page.obj.AA.unparse(resolved=True) == script


def test_rotation_keeps_info_beside_a_removed_pdfa_claim(tmp_path):
    """``metadata`` is recorded only when no metadata is left; here Info stays."""
    prepared, output, source = run(tmp_path, "rotate", pdfa_claim_and_info)
    assert removed(output) == {("pdfa_claim", source, "result.pdf")}
    with pikepdf.open(output / "result.pdf") as pdf:
        assert "/Metadata" not in pdf.Root
        assert str(pdf.docinfo["/Title"]) == "synthetic"


@pytest.mark.parametrize("operation", OPERATIONS)
def test_non_script_catalog_action_contributes_one_unknown_entry(tmp_path, operation):
    prepared, output, source = run(tmp_path, operation, catalog_action_without_script)
    assert losses(output) == (
        []
        if operation == "rotate"
        else [
            {"input_index": source, "output_file": name, "unknown_entries": 1, "kinds": []}
            for name in prepared.files
        ]
    )
    assert removed(output) == set()
    for name in prepared.files:
        with pikepdf.open(output / name) as pdf:
            assert ("/AA" in pdf.Root) == (operation == "rotate")


@pytest.mark.parametrize("variant", UNCOUNTED)
def test_empty_or_unclassified_entries_contribute_one_unknown_loss(tmp_path, variant):
    key = UNCOUNTED_KEYS[list(UNCOUNTED).index(variant)]
    for operation in ("rotate", "reorder"):
        work = tmp_path / operation
        work.mkdir()
        prepared, output, _ = run(work, operation, UNCOUNTED[variant])
        assert losses(output) == (
            []
            if operation == "rotate"
            else [
                {"input_index": 0, "output_file": "result.pdf", "unknown_entries": 1, "kinds": []}
            ]
        )
        assert removed(output) == set()
        with pikepdf.open(output / "result.pdf") as pdf:
            assert (key in pdf.Root) == (operation == "rotate")


def test_metadata_that_a_page_carries_stays_with_the_page(tmp_path):
    prepared, output, _ = run(tmp_path, "reorder", page_with_its_own_metadata)
    assert removed(output) == set()
    with pikepdf.open(output / "result.pdf") as pdf:
        carried = [page.obj.get("/Metadata") for page in pdf.pages]
        assert [item is not None for item in carried] == [False, False, True]
        assert carried[2].read_bytes() == b"<synthetic/>"


def _referencing(value):
    """A catalog with scripts, and an annotation that refers to a part of it by a private key."""

    def change(pdf):
        catalog_features(pdf)
        for key in ("/Names", "/OpenAction"):
            pdf.Root[key] = pdf.make_indirect(pdf.Root[key])
        link = Dictionary(
            Type=Name.Annot,
            Subtype=Name.Link,
            Rect=Array([10, 10, 20, 20]),
            A=Dictionary(S=Name.URI, URI=String("https://example.invalid/")),
        )
        if value is not None:
            link.Synthetic = value(pdf)
        with_annotation(pdf, 2, link)

    return change


@pytest.mark.parametrize("operation", [name for name in OPERATIONS if name != "rotate"])
def test_a_page_that_brings_the_source_catalog_along_is_refused(tmp_path, operation):
    # A page with an annotation cannot be deskewed; there the reference sits in the page itself.
    if operation == "deskew":

        def change(pdf):
            catalog_features(pdf)
            pdf.pages[1].obj.PieceInfo = Dictionary(Synthetic=pdf.Root)
    else:
        change = _referencing(lambda pdf: pdf.Root)
    build = scan_pdf if operation == "deskew" else identity_pdf
    sources = [build(tmp_path / "source.pdf", change=change)]
    if operation == "merge":
        sources.append(identity_pdf(tmp_path / "other.pdf", label="OTHER"))
    prepared, before, output = prepare(operation, sources), originals(sources), tmp_path / "run"
    with pytest.raises(IsolationError) as caught:
        prepared.apply(output)
    assert (caught.value.code, caught.value.context) == (
        "OUTPUT_INVALID",
        {"check": "stray_objects"},
    )
    assert not list(output.rglob("*.pdf")) and not (output / "COMPLETE").exists()
    assert originals(sources) == before


@pytest.mark.parametrize("operation", [name for name in OPERATIONS if name != "deskew"])
@pytest.mark.parametrize(
    "value", [None, lambda pdf: pdf.Root.Names, lambda pdf: pdf.Root.OpenAction]
)
def test_an_annotation_that_refers_to_less_than_the_catalog_is_kept(tmp_path, operation, value):
    _, output, _ = run(tmp_path, operation, _referencing(value))
    kept = 0
    for path in output.glob("*.pdf"):
        with pikepdf.open(path) as pdf:
            catalogs = [o for o in pdf.objects if isinstance(o, Dictionary) and "/Pages" in o]
            assert len(catalogs) == 1
            kept += sum("/Synthetic" in a for page in pdf.pages for a in page.get("/Annots", []))
    assert bool(kept) is (value is not None)


def test_rotation_keeps_a_reference_to_its_own_catalog(tmp_path):
    _, output, _ = run(tmp_path, "rotate", _referencing(lambda pdf: pdf.Root))
    with pikepdf.open(output / "result.pdf") as pdf:
        assert pdf.pages[1].Annots[0].Synthetic.objgen == pdf.Root.objgen
