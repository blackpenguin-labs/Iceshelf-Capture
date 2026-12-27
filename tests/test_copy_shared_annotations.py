"""Each occurrence of a repeated page owns its annotations (#65).

A `+copy` occurrence used to share the annotation objects of the first occurrence. Editing,
hiding, or removing an annotation on one page changed the other, and `/P` of the copy's
annotations led to the wrong page.
"""

import pikepdf
import pytest
from pikepdf import Array, Dictionary, Name, String

from tests.support_matrix_helpers import identity_pdf, prepare


def _annotated(pdf):
    page = pdf.pages[0]
    note = pdf.make_indirect(
        Dictionary(
            Type=Name.Annot, Subtype=Name.Text, Rect=Array([50, 50, 60, 60]),
            Contents=String("note"), P=page.obj,
        )
    )  # fmt: skip
    link = pdf.make_indirect(
        Dictionary(
            Type=Name.Annot, Subtype=Name.Link, Rect=Array([0, 0, 10, 10]), P=page.obj,
            Dest=Array([pdf.pages[1].obj, Name.Fit]),
        )
    )  # fmt: skip
    page.obj.Annots = Array([note, link])


def _output(tmp_path):
    source = identity_pdf(tmp_path / "in.pdf", change=_annotated)
    run = tmp_path / "out"
    prepared = prepare("copy", [source])
    prepared.apply(run)  # pages 1, 2, 3 and then a copy of page 1
    return pikepdf.open(run / prepared.files[0])


def test_control_the_copy_carries_the_same_annotation_content(tmp_path):
    with _output(tmp_path) as pdf:

        def facts(page):
            return [
                (str(a.Subtype), [float(v) for v in a.Rect], str(a.get("/Contents", "")))
                for a in page.obj.get("/Annots", [])
            ]

        assert len(pdf.pages) == 4
        assert facts(pdf.pages[3]) == facts(pdf.pages[0]) != []


def test_each_occurrence_has_its_own_annotation_objects_pointing_at_its_page(tmp_path):
    with _output(tmp_path) as pdf:
        pages = {page.obj.objgen: number for number, page in enumerate(pdf.pages, 1)}
        original, copy = pdf.pages[0].obj.Annots, pdf.pages[3].obj.Annots
        shared = {a.objgen for a in original} & {a.objgen for a in copy}
        assert not shared, f"annotation objects shared by page 1 and its copy: {sorted(shared)}"
        for number, annots in ((1, original), (4, copy)):
            pointing = [pages.get(a.P.objgen) for a in annots]
            assert pointing == [number] * len(annots), f"page {number}: /P refers to {pointing}"


def test_a_copied_note_and_its_popup_refer_to_each_other(tmp_path):
    def note_with_popup(pdf):
        page = pdf.pages[0]
        note = pdf.make_indirect(
            Dictionary(
                Type=Name.Annot, Subtype=Name.Text, Rect=Array([50, 50, 60, 60]),
                Contents=String("note"), P=page.obj,
            )
        )  # fmt: skip
        popup = pdf.make_indirect(
            Dictionary(
                Type=Name.Annot, Subtype=Name.Popup, Rect=Array([60, 60, 90, 90]),
                Parent=note, P=page.obj,
            )
        )  # fmt: skip
        note.Popup = popup
        page.obj.Annots = Array([note, popup])

    source = identity_pdf(tmp_path / "in.pdf", change=note_with_popup)
    prepared = prepare("copy", [source])
    prepared.apply(tmp_path / "out")
    with pikepdf.open(tmp_path / "out" / prepared.files[0]) as pdf:
        original, copy = pdf.pages[0].obj.Annots, pdf.pages[3].obj.Annots
        assert not {a.objgen for a in original} & {a.objgen for a in copy}
        for note, popup in (original, copy):
            assert note.Popup.objgen == popup.objgen
            assert popup.Parent.objgen == note.objgen


def test_a_copied_reply_refers_to_the_copied_note(tmp_path):
    def note_with_reply(pdf):
        page = pdf.pages[0]
        note = pdf.make_indirect(
            Dictionary(Type=Name.Annot, Subtype=Name.Text, Rect=Array([50, 50, 60, 60]))
        )
        reply = Dictionary(
            Type=Name.Annot, Subtype=Name.Text, Rect=Array([60, 50, 70, 60]), IRT=note
        )
        page.obj.Annots = Array([note, pdf.make_indirect(reply)])

    source = identity_pdf(tmp_path / "in.pdf", change=note_with_reply)
    prepared = prepare("copy", [source])
    prepared.apply(tmp_path / "out")
    with pikepdf.open(tmp_path / "out" / prepared.files[0]) as pdf:
        for page in (pdf.pages[0], pdf.pages[3]):
            note, reply = page.obj.Annots
            assert reply.IRT.objgen == note.objgen
        assert pdf.pages[3].obj.Annots[0].P.objgen == pdf.pages[3].obj.objgen


@pytest.mark.parametrize("operation", ["reorder", "copy"])
def test_two_source_pages_that_list_one_annotation_own_it_separately(tmp_path, operation):
    def shared_note(pdf):
        note = pdf.make_indirect(
            Dictionary(
                Type=Name.Annot, Subtype=Name.Text, Rect=Array([50, 50, 60, 60]),
                Contents=String("note"), P=pdf.pages[1].obj,
            )
        )  # fmt: skip
        for page in pdf.pages:
            page.obj.Annots = Array([note])

    source = identity_pdf(tmp_path / "in.pdf", change=shared_note)
    prepared = prepare(operation, [source])
    prepared.apply(tmp_path / "out")
    with pikepdf.open(tmp_path / "out" / prepared.files[0]) as pdf:
        notes = [page.obj.Annots[0] for page in pdf.pages]
        assert len({note.objgen for note in notes}) == len(pdf.pages) >= 3
        assert [note.P.objgen for note in notes] == [page.obj.objgen for page in pdf.pages]
        assert {str(note.Contents) for note in notes} == {"note"}


@pytest.mark.parametrize("action", [False, True])
def test_a_popup_listed_only_on_the_second_page_refers_to_the_note_of_that_page(tmp_path, action):
    def shared_note_with_popup(pdf):
        note = pdf.make_indirect(
            Dictionary(Type=Name.Annot, Subtype=Name.Text, Rect=Array([50, 50, 60, 60]))
        )
        popup = pdf.make_indirect(
            Dictionary(
                Type=Name.Annot, Subtype=Name.Popup, Rect=Array([60, 60, 90, 90]), Parent=note
            )
        )
        note.Popup = popup
        if action:  # PDF gives a popup no action; one that is there anyway stays with its page
            popup.AA = Dictionary(E=Dictionary(S=Name.Hide, T=String("other")))
        pdf.pages[0].obj.Annots = Array([note])
        pdf.pages[1].obj.Annots = Array([note, popup])

    source = identity_pdf(tmp_path / "in.pdf", change=shared_note_with_popup)
    prepared = prepare("copy", [source])
    prepared.apply(tmp_path / "out")
    with pikepdf.open(tmp_path / "out" / prepared.files[0]) as pdf:
        first, (note, popup) = pdf.pages[0].obj.Annots[0], pdf.pages[1].obj.Annots
        assert first.objgen != note.objgen
        assert popup.Parent.objgen == note.objgen
        assert note.Popup.objgen == popup.objgen
        # The note of page 1 and its copy open a popup of their own that leads back to them.
        repeated = pdf.pages[3].obj.Annots[0]
        for own in (first, repeated):
            assert own.Popup.Parent.objgen == own.objgen
        assert len({n.Popup.objgen for n in (first, note, repeated)}) == 3
        for page in (pdf.pages[0], pdf.pages[1], pdf.pages[3]):
            own, popup = page.obj.Annots
            assert (own.Popup.objgen, popup.Parent.objgen) == (popup.objgen, own.objgen)
            assert popup.get("/P", page.obj).objgen == page.obj.objgen
        assert ["/AA" in page.obj.Annots[1] for page in (pdf.pages[0], pdf.pages[1])] == [
            False,
            action,
        ]
    # Every reference leads to a listed annotation again, so the output can be planned itself.
    prepare("copy", [tmp_path / "out" / prepared.files[0]])


def test_a_popup_on_another_page_than_its_only_note_stays_as_it_is(tmp_path):
    def split_pair(pdf):
        note = pdf.make_indirect(
            Dictionary(Type=Name.Annot, Subtype=Name.Text, Rect=Array([50, 50, 60, 60]))
        )
        note.Popup = pdf.make_indirect(
            Dictionary(
                Type=Name.Annot, Subtype=Name.Popup, Rect=Array([60, 60, 90, 90]), Parent=note
            )
        )
        pdf.pages[0].obj.Annots = Array([note])
        pdf.pages[1].obj.Annots = Array([note.Popup])

    source = identity_pdf(tmp_path / "in.pdf", change=split_pair)
    prepared = prepare("reorder", [source])
    prepared.apply(tmp_path / "out")
    with pikepdf.open(tmp_path / "out" / prepared.files[0]) as pdf:
        listed = [a for page in pdf.pages for a in page.obj.get("/Annots", ())]
        (note,) = [a for a in listed if a.Subtype == Name.Text]
        (popup,) = [a for a in listed if a.Subtype == Name.Popup]
        assert note.Popup.objgen == popup.objgen
        assert popup.Parent.objgen == note.objgen
