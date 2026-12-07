"""AcroForm composition through real plan/1 and plan/2 Apply, read back with PDFium."""

import json

import pikepdf
import pytest
from pikepdf import Array, Dictionary, Name

from iceshelf_capture import limits
from iceshelf_capture.execution import apply_plan
from iceshelf_capture.planning import create_plan
from iceshelf_capture.worker_runner import inventory_snapshot_result
from tests.form_acceptance_helpers import GOTO_GONE, GOTO_KEPT, PAGES, acceptance_form
from tests.form_helpers import blank, sample_form, save
from tests.form_output_checks import assert_field_keys, audit, field_names, removed, widget
from tests.form_pdfium import read_form, render_page

PLAIN_NAMES = [n for names in PAGES.values() for n in names]  # Twin and Mode have two widgets


@pytest.fixture
def source(tmp_path):
    return acceptance_form(tmp_path / "form.pdf")


def observed(path):
    return inventory_snapshot_result(path.read_bytes(), mode=limits.DEFAULT_MODE)


def test_the_independent_reader_sees_the_source_form(source):
    pages = read_form(source)
    assert [[w[0] for w in page] for page in pages] == [PAGES[n] for n in range(1, 6)]
    by_name = {w[0]: w for page in pages for w in page}
    assert by_name["Name"][2] == "Ada" and by_name["Agree"][3] is True
    assert by_name["Pick"][2] == "beta" and by_name["Address.Street"][4] == 4096


def test_reorder_keeps_fields_values_states_and_pixels(source, tmp_path):
    order = (3, 2, 1, 5, 4)
    apply_plan(create_plan(source, order=order), source, tmp_path / "out")
    result = tmp_path / "out" / "result.pdf"
    before, after = read_form(source), read_form(result)
    for number, source_page in enumerate(order):
        assert after[number] == before[source_page - 1]
        assert (
            render_page(result, number).tobytes() == render_page(source, source_page - 1).tobytes()
        )
    # The widget appearance is really drawn: the dark Name field of source page 1.
    assert render_page(result, 2).getpixel((30, 25)) == (51, 51, 51)
    # Hidden field Ghost has no widget; the actions of Script, Web, and Audited are removed.
    assert removed(tmp_path / "out") == {
        ("form_actions", 0, "result.pdf"),
        ("form_fields", 0, "result.pdf"),
    }
    audit(result)
    with pikepdf.open(result) as pdf:
        assert_field_keys(pdf)
        names = field_names(pdf)
        assert "Ghost" not in names
        assert sorted(names) == sorted({n for n in PLAIN_NAMES if n != "Ghost"})
        form = pdf.Root.AcroForm
        assert not {"/DA", "/Q", "/CO", "/XFA", "/SigFlags"} & set(form.keys())
        assert "/NeedAppearances" not in form and "/Helv" in form.DR.Font
        # Inherited and AcroForm-level attributes are explicit on every terminal field.
        street = widget(pdf, 1, "Address.Street")
        assert (str(street.DA), street.Ff, street.FT) == ("/Helv 12 Tf 0 g", 4096, Name.Tx)
        city = widget(pdf, 1, "Address.City")
        assert str(city.DA) == "/Helv 8 Tf 0 g"
        assert str(widget(pdf, 3, "Name").DA) == "/Helv 0 Tf 0 g"
        assert widget(pdf, 2, "Pick").Q == 1
        # The radio group keeps both widgets, in the output page order.
        radio = widget(pdf, 2, "Mode").Parent
        assert [k.objgen for k in radio.Kids] == [
            pdf.pages[0].Annots[0].objgen,
            pdf.pages[1].Annots[3].objgen,
        ]


def test_exclusion_drops_fields_without_widgets_and_retargets_goto(source, tmp_path):
    apply_plan(
        create_plan(source, order=(3, 1, 2, 5), exclusions=((4, "gone"),)), source, tmp_path / "out"
    )
    result = tmp_path / "out" / "result.pdf"
    before, after = read_form(source), read_form(result)
    assert after == [before[2], before[0], before[1], before[4]]
    assert removed(tmp_path / "out") == {
        ("form_actions", 0, "result.pdf"),
        ("form_fields", 0, "result.pdf"),
    }
    audit(result)
    with pikepdf.open(result) as pdf:
        names = field_names(pdf)
        assert "Last" not in names and "Ghost" not in names and names.count("Twin") == 1
        kept = widget(pdf, 3, GOTO_KEPT)
        assert kept.A.S == Name.GoTo
        assert kept.A.D[0].objgen == pdf.pages[0].obj.objgen  # source page 3 is output page 1
        assert "/A" not in widget(pdf, 3, GOTO_GONE)
        assert len(widget(pdf, 2, "Twin").Parent.Kids) == 1  # page 4's widget is gone
    # Excluding only the page whose fields have a widget elsewhere loses no field.
    again = tmp_path / "again"
    apply_plan(create_plan(source, order=(1, 2, 3, 5), exclusions=((4, "x"),)), source, again)
    assert ("form_fields", 0, "result.pdf") in removed(again)


def test_no_action_no_record_for_a_plain_form(tmp_path):
    with sample_form(blank()) as pdf:
        path = save(pdf, tmp_path / "plain.pdf")
    apply_plan(create_plan(path, order=(2, 1, 3)), path, tmp_path / "out")
    assert removed(tmp_path / "out") == {("form_fields", 0, "result.pdf")}  # only the Ghost field
    before, after = read_form(path), read_form(tmp_path / "out" / "result.pdf")
    assert after == [before[1], before[0], before[2]]
    audit(tmp_path / "out" / "result.pdf")


def test_plan_1_keeps_the_form_by_digest(source, tmp_path):
    apply_plan(create_plan(source, ((1, 90), (3, 180))), source, tmp_path / "out")
    result = tmp_path / "out" / "result.pdf"
    original, rotated = observed(source), observed(result)
    assert original.form_digest == rotated.form_digest and rotated.form_digest is not None
    assert read_form(result) == read_form(source)
    assert json.loads((tmp_path / "out" / "features.json").read_bytes())["removed"] == []
    with pikepdf.open(result) as pdf:  # actions and /CO stay in a rotation-only rewrite
        assert "/CO" in pdf.Root.AcroForm and "/A" in widget(pdf, 1, "Script")


def test_named_goto_is_made_explicit_and_widget_dest_is_removed(source, tmp_path):
    named = tmp_path / "named.pdf"
    with pikepdf.open(source) as pdf:
        pdf.Root.Dests = Dictionary(Target=Array([pdf.pages[2].obj, Name.Fit]))
        widget(pdf, 2, GOTO_KEPT).A.D = Name.Target
        widget(pdf, 1, "Web").Dest = Array([pdf.pages[1].obj, Name.Fit])
        pdf.save(named)
    apply_plan(create_plan(named, order=(3, 2, 1, 5, 4)), named, tmp_path / "out")
    result = tmp_path / "out" / "result.pdf"
    audit(result)
    with pikepdf.open(result) as pdf:
        kept = widget(pdf, 2, GOTO_KEPT)
        assert isinstance(kept.A.D, Array) and kept.A.D[0].objgen == pdf.pages[0].obj.objgen
        assert "/Dest" not in widget(pdf, 3, "Web")
    assert ("form_actions", 0, "result.pdf") in removed(tmp_path / "out")
