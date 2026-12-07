"""Stale copies of source fields: form-referencing actions are pruned, the output is checked."""

import pikepdf
import pytest
from pikepdf import Array, Dictionary, Name, String

from iceshelf_capture import limits
from iceshelf_capture.batch_compose import create_batch_plan, parse_layout
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.errors import IsolationError
from iceshelf_capture.execution import apply_plan
from iceshelf_capture.feature_verification import verify_output
from iceshelf_capture.native_form import form_evidence
from iceshelf_capture.native_form_strays import form_strays
from iceshelf_capture.planning import create_plan
from iceshelf_capture.worker_runner import inventory_snapshot_result
from tests.form_helpers import attach, blank, field, save, widget
from tests.form_output_checks import audit, field_names, removed
from tests.form_pdfium import read_form
from tests.test_form_acceptance import observed


def link(pdf, page, **entries):
    annotation = pdf.make_indirect(
        Dictionary(Type=Name.Annot, Subtype=Name.Link, Rect=Array([0, 0, 5, 5]), **entries)
    )
    target = pdf.pages[page - 1].obj
    if "/Annots" not in target:
        target.Annots = Array()
    target.Annots.append(annotation)
    return annotation


def two_fields():
    """Pages 1 and 2 each with one field; page 1 has a link that resets both."""
    pdf = blank(2)
    first = field(pdf, "A", widget(pdf, 1), FT=Name.Tx, V=String("x"))
    second = field(pdf, "B", widget(pdf, 2), FT=Name.Tx, V=String("y"))
    attach(pdf, first, second)
    return pdf, first, second


@pytest.fixture
def reset_form(tmp_path):
    pdf, first, second = two_fields()
    link(pdf, 1, A=Dictionary(S=Name.ResetForm, Fields=Array([first, second])))
    with pdf:
        return save(pdf, tmp_path / "reset.pdf")


def apply_order(source, tmp_path, order, **kwargs):
    apply_plan(create_plan(source, order=order, **kwargs), source, tmp_path / "out")
    return tmp_path / "out" / "result.pdf"


def test_a_resetform_link_keeps_no_stale_field_when_all_pages_stay(reset_form, tmp_path):
    result = apply_order(reset_form, tmp_path, (2, 1))
    audit(result)
    with pikepdf.open(result) as pdf:
        (annotation,) = [a for a in pdf.pages[1].Annots if a.Subtype == Name.Link]
        assert "/A" not in annotation  # the link stays, only its action goes
        assert field_names(pdf) == ["A", "B"]
    assert read_form(result) == [read_form(reset_form)[1], read_form(reset_form)[0]]
    assert ("form_actions", 0, "result.pdf") in removed(tmp_path / "out")


def test_excluded_pages_do_not_leak_through_the_action(reset_form, tmp_path):
    result = apply_order(reset_form, tmp_path, (1,), exclusions=((2, "gone"),))
    audit(result)
    with pikepdf.open(result) as pdf:
        assert field_names(pdf) == ["A"]
        # Nothing of the excluded page's field is left anywhere in the file.
        assert not [
            o for o in pdf.objects if isinstance(o, pikepdf.Dictionary) and o.get("/T") == "B"
        ]
    assert ("form_actions", 0, "result.pdf") in removed(tmp_path / "out")


def test_an_input_with_a_form_and_no_kept_field_is_cleaned_too(tmp_path):
    pdf = blank(2)
    hidden = field(pdf, "B", widget(pdf, 2), FT=Name.Tx, V=String("y"))
    attach(pdf, hidden)
    link(pdf, 1, A=Dictionary(S=Name.ResetForm, Fields=Array([hidden])))
    with pdf:
        source = save(pdf, tmp_path / "late.pdf")
    result = apply_order(source, tmp_path, (1,), exclusions=((2, "gone"),))
    with pikepdf.open(result) as pdf:
        assert "/AcroForm" not in pdf.Root and "/A" not in pdf.pages[0].Annots[0]
        assert form_strays(pdf) is False
        assert not [o for o in pdf.objects if isinstance(o, pikepdf.Dictionary) and "/T" in o]
    assert removed(tmp_path / "out") == {
        ("form_actions", 0, "result.pdf"),
        ("form_fields", 0, "result.pdf"),
    }


@pytest.mark.parametrize("action", [Name.SubmitForm, Name.ImportData, Name.Hide])
def test_other_form_actions_and_page_triggers_are_removed(tmp_path, action):
    pdf, first, second = two_fields()
    step = Dictionary(S=action, T=second, F=String("x"), Fields=Array([second]))
    link(pdf, 1, A=step)
    pdf.pages[0].obj.AA = Dictionary(O=Dictionary(S=action, T=second))
    # Not a Link: any non-widget annotation can carry an action.
    pdf.pages[0].obj.Annots.append(
        pdf.make_indirect(
            Dictionary(Subtype=Name.Text, Rect=Array([0, 0, 5, 5]), A=Dictionary(S=action, T=first))
        )
    )
    with pdf:
        source = save(pdf, tmp_path / "actions.pdf")
    assert observed(source).form.page_actions == (1,)
    result = apply_order(source, tmp_path, (2, 1))
    audit(result)
    with pikepdf.open(result) as pdf:
        assert "/AA" not in pdf.pages[1].obj
        assert all("/A" not in a for a in pdf.pages[1].Annots if a.Subtype != Name.Widget)
    assert ("form_actions", 0, "result.pdf") in removed(tmp_path / "out")


def test_a_chain_is_cut_at_the_form_action_and_the_goto_stays(tmp_path):
    pdf, first, second = two_fields()
    reset = Dictionary(S=Name.SubmitForm, T=first)
    goto = Dictionary(S=Name.GoTo, D=Array([pdf.pages[1].obj, Name.Fit]), Next=reset)
    link(pdf, 1, A=goto)
    with pdf:
        source = save(pdf, tmp_path / "chain.pdf")
    result = apply_order(source, tmp_path, (1, 2))
    audit(result)
    with pikepdf.open(result) as pdf:
        (annotation,) = [a for a in pdf.pages[0].Annots if a.Subtype == Name.Link]
        assert annotation.A.S == Name.GoTo and "/Next" not in annotation.A
        assert annotation.A.D[0].objgen == pdf.pages[1].obj.objgen


def form_less(tmp_path, name):
    pdf = blank(2)
    link(pdf, 1, A=Dictionary(S=Name.ResetForm))
    link(pdf, 2, A=Dictionary(S=Name.ResetForm))
    with pdf:
        return save(pdf, tmp_path / name)


def test_a_form_less_input_keeps_its_actions_unless_the_output_has_a_form(tmp_path):
    plain = form_less(tmp_path, "plain.pdf")
    result = apply_order(plain, tmp_path, (2, 1))
    with pikepdf.open(result) as pdf:
        assert pdf.pages[0].Annots[0].A.S == Name.ResetForm
    assert observed(plain).form_digest == observed(result).form_digest
    assert removed(tmp_path / "out") == set()
    pdf, _, _ = two_fields()
    with pdf:
        form = save(pdf, tmp_path / "form.pdf")
    layout = parse_layout(
        b'{"schema_version":"layout/1","outputs":[{"pages":["1:1","2:1","2:2"]},{"pages":["1:2"]}]}'
    )
    apply_batch_plan(create_batch_plan([plain, form], layout), [plain, form], tmp_path / "merged")
    assert {r for r in removed(tmp_path / "merged") if r[0] == "form_actions"} == {
        ("form_actions", 0, "result-1.pdf")
    }
    with pikepdf.open(tmp_path / "merged" / "result-1.pdf") as pdf:
        assert "/A" not in pdf.pages[0].Annots[0]
    with pikepdf.open(tmp_path / "merged" / "result-2.pdf") as pdf:
        assert pdf.pages[0].Annots[0].A.S == Name.ResetForm


def test_plan_1_keeps_the_action(reset_form, tmp_path):
    apply_plan(create_plan(reset_form, ((1, 90),)), reset_form, tmp_path / "out")
    with pikepdf.open(tmp_path / "out" / "result.pdf") as pdf:
        link_annotation = [a for a in pdf.pages[0].Annots if a.Subtype == Name.Link][0]
        assert link_annotation.A.S == Name.ResetForm


@pytest.fixture
def composed(reset_form, tmp_path):
    result = apply_order(reset_form, tmp_path, (2, 1))
    return observed(reset_form), result, tmp_path


def verified(path, tmp_path, change):
    altered = tmp_path / "altered.pdf"
    with pikepdf.open(path) as pdf:
        change(pdf)
        pdf.save(altered)
    return inventory_snapshot_result(
        altered.read_bytes(), mode=limits.DEFAULT_MODE, operation="verify"
    )


def stale_field_via_link(pdf):
    stale = pdf.make_indirect(Dictionary(T=String("Ghost"), FT=Name.Tx))
    annotation = [a for a in pdf.pages[1].Annots if a.Subtype == Name.Link][0]
    annotation.A = Dictionary(S=Name.Hide, T=stale)


def stale_widget_via_link(pdf):
    page = pdf.pages[0]
    stale = pdf.make_indirect(
        Dictionary(Type=Name.Annot, Subtype=Name.Widget, Rect=Array([0, 0, 1, 1]), P=page.obj)
    )
    annotation = [a for a in pdf.pages[1].Annots if a.Subtype == Name.Link][0]
    annotation.A = Dictionary(S=Name.Hide, T=stale)


def stale_page_via_link(pdf):
    orphan = pdf.make_indirect(Dictionary(Type=Name.Page, MediaBox=Array([0, 0, 10, 10])))
    [a for a in pdf.pages[1].Annots if a.Subtype == Name.Link][0].Stray = orphan


def leftover_action(pdf):
    [a for a in pdf.pages[1].Annots if a.Subtype == Name.Link][0].A = Dictionary(S=Name.ResetForm)


@pytest.mark.parametrize(
    "tamper", [stale_field_via_link, stale_widget_via_link, stale_page_via_link]
)
def test_stale_copies_are_flagged_and_rejected(composed, tamper):
    original, result, tmp_path = composed
    checked = verified(result, tmp_path, tamper)
    assert checked.form_strays is True
    with pytest.raises(IsolationError, match="OUTPUT_INVALID"):
        verify_output(checked, [original], ((0, 2), (0, 1)), rewrite_only=False)


def test_a_leftover_form_action_changes_the_evidence(composed):
    original, result, tmp_path = composed
    checked = verified(result, tmp_path, leftover_action)
    assert checked.form_strays is False
    with pytest.raises(IsolationError, match="OUTPUT_INVALID"):
        verify_output(checked, [original], ((0, 2), (0, 1)), rewrite_only=False)


def test_unknown_or_true_is_rejected_for_plan_2_to_4(composed):
    original, result, tmp_path = composed
    checked = verified(result, tmp_path, lambda pdf: None)
    verify_output(checked, [original], ((0, 2), (0, 1)), rewrite_only=False)
    for value in (True, None):
        forged = checked.model_copy(update={"form_strays": value})
        with pytest.raises(IsolationError, match="OUTPUT_INVALID"):
            verify_output(forged, [original], ((0, 2), (0, 1)), rewrite_only=False)


def test_plan_1_ignores_the_stray_flag(reset_form, tmp_path):
    apply_plan(create_plan(reset_form, ((1, 90),)), reset_form, tmp_path / "out")
    checked = verified(tmp_path / "out" / "result.pdf", tmp_path, lambda pdf: None)
    forged = checked.model_copy(update={"form_strays": True})
    verify_output(forged, [observed(reset_form)], ((0, 1), (0, 2)), rewrite_only=True)


def test_the_search_bound_makes_the_answer_unknown(composed, monkeypatch):
    from iceshelf_capture import native_form_strays

    _, result, _ = composed
    with pikepdf.open(result) as pdf:
        assert form_strays(pdf) is False
        monkeypatch.setattr(native_form_strays, "MAX_NODES", 5)
        assert form_strays(pdf) is None


def test_legitimate_nested_page_trees_are_not_strays(tmp_path):
    with blank(4) as pdf:
        kid = widget(pdf, 4, T=String("t"), FT=Name.Tx)
        attach(pdf, kid)
        tree = pdf.Root.Pages
        nested = pdf.make_indirect(
            Dictionary(Type=Name.Pages, Kids=Array(list(tree.Kids)[2:]), Count=2, Parent=tree)
        )
        for page in list(tree.Kids)[2:]:
            page.Parent = nested
        tree.Kids = Array([*list(tree.Kids)[:2], nested])
        assert form_strays(pdf) is False
        assert len(form_evidence(pdf).fields) == 1
        pdf.Root.Stray = pdf.make_indirect(Dictionary(Type=Name.Pages, Kids=Array(), Count=0))
        assert form_strays(pdf) is True
