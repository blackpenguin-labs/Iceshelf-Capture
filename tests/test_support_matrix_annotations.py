"""Annotation preservation and deskew outcomes in the support matrix (#19)."""

import pikepdf
import pytest
from pikepdf import Array, Dictionary, Name, String

from iceshelf_capture.batch_compose import _plan_from_inventories, parse_layout
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.pdf_io import inspect_pdf
from tests.support_matrix_helpers import (
    assert_outputs,
    assert_rejected,
    identity_pdf,
    prepare,
    removed,
    scan_pdf,
    with_annotation,
)


def add_annotations(pdf, kind, page, prefix=""):
    """Annotations of ``kind`` on ``page``; ``prefix`` marks the contents of one input."""

    def annotation(subtype, contents):
        return Dictionary(
            Type=Name.Annot,
            Subtype=subtype,
            Rect=Array([10, 20, 30, 40]),
            Contents=String(prefix + contents),
        )

    if kind == "A5":
        for subtype, text in [
            (Name.Text, "original"),
            (Name.Text, "reply"),
            (Name.Text, "parent"),
            (Name.Popup, "popup"),
        ]:
            with_annotation(pdf, page, annotation(subtype, text))
        a, b, c, d = pdf.pages[page - 1].obj.Annots
        b.IRT = a
        c.Popup = d
        d.Parent = c
        return
    subtype = {"A1": Name.Link, "A2": Name.Text, "A3": Name.FileAttachment, "A4": Name.Synthetic}[
        kind
    ]
    item = annotation(subtype, kind)
    if kind == "A1":
        item.A = Dictionary(S=Name.URI, URI=String("https://example.invalid/"))
    if kind == "A2":
        item.AP = Dictionary(
            N=pdf.make_stream(
                b"q Q", Type=Name.XObject, Subtype=Name.Form, BBox=Array([0, 0, 20, 20])
            )
        )
    if kind == "A3":
        item.FS = Dictionary(
            Type=Name.Filespec,
            F=String("synthetic.txt"),
            EF=Dictionary(F=pdf.make_stream(b"synthetic attachment")),
        )
    with_annotation(pdf, page, item)


def check_annotations(prepared, output, kind, annotated_page, prefixes=("",)):
    for filename, occurrences in zip(prepared.files, prepared.pages, strict=True):
        with pikepdf.open(output / filename) as pdf:
            for page, occurrence in zip(pdf.pages, occurrences, strict=True):
                annots = page.obj.get("/Annots", [])
                expected = occurrence.page == annotated_page
                assert len(annots) == (4 if kind == "A5" and expected else int(expected))
                if not expected:
                    continue
                subtypes = {
                    "A1": [Name.Link],
                    "A2": [Name.Text],
                    "A3": [Name.FileAttachment],
                    "A4": [Name.Synthetic],
                    "A5": [Name.Text, Name.Text, Name.Text, Name.Popup],
                }[kind]
                contents = ["original", "reply", "parent", "popup"] if kind == "A5" else [kind]
                for annot, subtype, text in zip(annots, subtypes, contents, strict=True):
                    assert annot.Subtype == subtype
                    assert list(annot.Rect) == [10, 20, 30, 40]
                    assert str(annot.Contents) == prefixes[occurrence.source] + text
                if kind == "A1":
                    assert str(annots[0].A.URI) == "https://example.invalid/"
                if kind == "A2":
                    assert annots[0].AP.N.read_bytes() == b"q Q"
                if kind == "A3":
                    assert annots[0].FS.EF.F.read_bytes() == b"synthetic attachment"
                if kind == "A5":
                    assert annots[1].IRT.objgen == annots[0].objgen
                    assert annots[2].Popup.objgen == annots[3].objgen
                    assert annots[3].Parent.objgen == annots[2].objgen


@pytest.mark.parametrize("kind", ["A1", "A2", "A3", "A4", "A5"])
@pytest.mark.parametrize("name", ["rotate", "reorder", "exclude", "split", "merge", "copy"])
def test_annotations_preserved(tmp_path, kind, name):
    sources = [
        identity_pdf(tmp_path / "first.pdf", change=lambda pdf: add_annotations(pdf, kind, 2))
    ]
    if name == "merge":
        sources.append(
            identity_pdf(
                tmp_path / "second.pdf",
                label="OTHER",
                change=lambda pdf: add_annotations(pdf, kind, 2, "OTHER "),
            )
        )
    before = [p.read_bytes() for p in sources]
    prepared = prepare(name, sources)
    output = tmp_path / "run"
    prepared.apply(output)
    assert_outputs(prepared, sources, output)
    check_annotations(prepared, output, kind, 2, ("", "OTHER "))
    assert removed(output) == set()
    assert [p.read_bytes() for p in sources] == before


@pytest.mark.parametrize("kind", ["A1", "A2", "A3", "A4", "A5"])
def test_copied_annotated_page(tmp_path, kind):
    source = identity_pdf(tmp_path / "source.pdf", change=lambda pdf: add_annotations(pdf, kind, 1))
    before = source.read_bytes()
    prepared = prepare("copy", [source])
    output = tmp_path / "run"
    prepared.apply(output)
    assert_outputs(prepared, [source], output)
    check_annotations(prepared, output, kind, 1)
    assert removed(output) == set()
    assert source.read_bytes() == before


@pytest.mark.parametrize("kind", ["A1", "A2", "A3", "A4"])
def test_deskew_rejects_annotations_on_selected_page(tmp_path, kind):
    source = scan_pdf(tmp_path / "source.pdf", change=lambda pdf: add_annotations(pdf, kind, 1))
    error = assert_rejected(
        lambda: prepare("deskew", [source]),
        sources=[source],
        output=tmp_path / "run",
        code="DESKEW_REJECTED",
    )
    assert [(item.output_index, item.page_index, item.reason) for item in error.rejected] == [
        (1, 1, "annotations")
    ]


@pytest.mark.parametrize("kind", ["A1", "A2", "A3", "A4"])
def test_deskew_preserves_annotations_on_other_page(tmp_path, kind):
    source = scan_pdf(tmp_path / "source.pdf", change=lambda pdf: add_annotations(pdf, kind, 2))
    before = source.read_bytes()
    prepared = prepare("deskew", [source])
    output = tmp_path / "run"
    prepared.apply(output)
    assert_outputs(prepared, [source], output)
    check_annotations(prepared, output, kind, 2)
    assert removed(output) == set()
    assert source.read_bytes() == before


def test_a_form_widget_on_the_deskewed_page_is_unsupported_feature(tmp_path):
    """Not DESKEW_REJECTED: the form check comes first, at the planner and at Apply."""

    def form(pdf):
        field = pdf.make_indirect(
            Dictionary(
                Type=Name.Annot,
                Subtype=Name.Widget,
                FT=Name.Tx,
                T=String("field"),
                V=String("value"),
                Rect=Array([10, 20, 60, 40]),
            )
        )
        pdf.pages[0].obj.Annots = Array([field])
        pdf.Root.AcroForm = Dictionary(Fields=Array([field]))

    source = scan_pdf(tmp_path / "source.pdf", change=form)
    output = tmp_path / "run"
    reason = "has form fields and cannot be deskewed"
    assert_rejected(
        lambda: prepare("deskew", [source]), sources=[source], output=output, mentions=reason
    )
    # A plan built without the planner, so that the widget reaches Apply's own check.
    layout = parse_layout(
        b'{"schema_version":"layout/2","outputs":[{"pages":["1:1~3.00","1:2","1:3"]}]}'
    )
    plan = _plan_from_inventories([inspect_pdf(source)], layout)
    assert_rejected(
        lambda: apply_batch_plan(plan, [source], output),
        sources=[source],
        output=output,
        mentions=reason,
    )
