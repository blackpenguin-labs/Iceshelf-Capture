"""Fresh-worker verification of composed forms fails closed on tampered outputs."""

import pikepdf
import pytest
from pikepdf import Array, Dictionary, Name, String

from iceshelf_capture import limits
from iceshelf_capture.errors import IsolationError
from iceshelf_capture.execution import apply_plan
from iceshelf_capture.feature_verification import check_transform, make_report, verify_output
from iceshelf_capture.planning import create_plan
from iceshelf_capture.worker_protocol import TransformResult
from iceshelf_capture.worker_runner import inventory_snapshot_result
from tests.form_acceptance_helpers import acceptance_form
from tests.form_output_checks import widget, widget_name

ORDER = (3, 2, 1, 5, 4)
MAPPING = tuple((0, n) for n in ORDER)


@pytest.fixture
def composed(tmp_path):
    source = acceptance_form(tmp_path / "form.pdf")
    apply_plan(create_plan(source, order=ORDER), source, tmp_path / "out")
    original = inventory_snapshot_result(source.read_bytes(), mode=limits.DEFAULT_MODE)
    return original, tmp_path / "out" / "result.pdf", tmp_path


def checked_after(path, tmp_path, change=None):
    """Re-observe the (optionally altered) output in a fresh worker, like Apply does."""
    if change is not None:
        altered = tmp_path / "altered.pdf"
        with pikepdf.open(path) as pdf:
            change(pdf)
            pdf.save(altered)
        path = altered
    return inventory_snapshot_result(
        path.read_bytes(), mode=limits.DEFAULT_MODE, operation="verify"
    )


def stray_widget(pdf):
    page = pdf.pages[0]
    return pdf.make_indirect(
        Dictionary(
            Type=Name.Annot,
            Subtype=Name.Widget,
            Rect=Array([0, 0, 5, 5]),
            T=String("Extra"),
            FT=Name.Tx,
            P=page.obj,
        )
    )


def change_value(pdf):
    widget(pdf, 3, "Name").V = String("Eve")


def change_state(pdf):
    widget(pdf, 3, "Agree").AS = Name.Off


def change_border_style(pdf):
    widget(pdf, 3, "Name").BS = Dictionary(W=3, S=Name.S)


def change_kid_default_appearance(pdf):
    widget(pdf, 1, "Mode").DA = String("/Helv 9 Tf 0 g")  # a radio kid, not a merged field


def change_first_value(pdf):
    widget(pdf, 1, "Name").V = String("Eve")  # page 1 stays page 1 in a rotation-only rewrite


def _terminal(pdf, name):
    page = next(
        p
        for p in pdf.pages
        if any(a.get("/Subtype") == Name.Widget and widget_name(a) == name for a in p.Annots)
    )
    return next(
        a for a in page.Annots if a.get("/Subtype") == Name.Widget and widget_name(a) == name
    )


def change_terminal_tooltip(pdf):
    _terminal(pdf, "Audited").Parent.TU = String("Other")


def change_ancestor_tooltip(pdf):
    _terminal(pdf, "Address.Street").Parent.TM = String("other")


def change_merged_tooltip(pdf):
    _terminal(pdf, "Name").TU = String("Other")


def add_unknown_key(pdf):
    _terminal(pdf, "Audited").Parent.Extra = Name.Surprise


def drop_extra_key(pdf):
    del _terminal(pdf, "Audited").Parent["/Custom"]


def rename_field(pdf):
    widget(pdf, 3, "Name").T = String("Alias")


def extra_widget(pdf):
    extra = stray_widget(pdf)
    pdf.pages[0].Annots.append(extra)  # on a page, in no field


def extra_field(pdf):
    extra = stray_widget(pdf)
    pdf.pages[0].Annots.append(extra)
    pdf.Root.AcroForm.Fields.append(extra)


def orphan_page(pdf):
    # A page object copied along with a field but outside the page tree.
    orphan = pdf.make_indirect(Dictionary(Type=Name.Page, MediaBox=Array([0, 0, 10, 10])))
    widget(pdf, 3, "Name").Stray = Dictionary(Reference=orphan)


def leftover_widget_action(pdf):
    widget(pdf, 3, "Script").A = Dictionary(S=Name.JavaScript, JS=String("app.alert(1)"))


def leftover_widget_aa(pdf):
    widget(pdf, 3, "Web").AA = Dictionary(K=Dictionary(S=Name.JavaScript, JS=String("x")))


def leftover_field_aa(pdf):
    widget(pdf, 1, "Audited").Parent.AA = Dictionary(
        K=Dictionary(S=Name.JavaScript, JS=String("y"))
    )


def leftover_calculation_order(pdf):
    pdf.Root.AcroForm.CO = Array([])


def need_appearances(pdf):
    pdf.Root.AcroForm.NeedAppearances = True


def changed_resources(pdf):
    pdf.Root.AcroForm.DR.Font.Helv.BaseFont = Name.Courier


def lost_xfa_marker(pdf):
    pdf.Root.AcroForm.XFA = String("synthetic")


def dropped_form(pdf):
    del pdf.Root.AcroForm


TAMPERS = [
    change_value,
    change_state,
    change_border_style,
    change_kid_default_appearance,
    change_terminal_tooltip,
    change_ancestor_tooltip,
    change_merged_tooltip,
    add_unknown_key,
    drop_extra_key,
    rename_field,
    extra_widget,
    extra_field,
    orphan_page,
    leftover_widget_action,
    leftover_widget_aa,
    leftover_field_aa,
    leftover_calculation_order,
    need_appearances,
    changed_resources,
    lost_xfa_marker,
    dropped_form,
]


def test_untouched_output_verifies(composed):
    original, result, tmp_path = composed
    verify_output(checked_after(result, tmp_path), [original], MAPPING, rewrite_only=False)


@pytest.mark.parametrize("tamper", TAMPERS, ids=lambda f: f.__name__)
def test_tampered_output_is_output_invalid(composed, tamper):
    original, result, tmp_path = composed
    checked = checked_after(result, tmp_path, tamper)
    with pytest.raises(IsolationError, match="OUTPUT_INVALID"):
        verify_output(checked, [original], MAPPING, rewrite_only=False)


def test_the_orphan_page_alone_is_a_stray_not_a_form_problem(composed):
    _, result, tmp_path = composed
    checked = checked_after(result, tmp_path, orphan_page)
    assert checked.form_strays is True and checked.features.form_problem is None


def test_plan_1_output_must_keep_the_source_form(tmp_path):
    source = acceptance_form(tmp_path / "form.pdf")
    apply_plan(create_plan(source, ((1, 90),)), source, tmp_path / "out")
    original = inventory_snapshot_result(source.read_bytes(), mode=limits.DEFAULT_MODE)
    result = tmp_path / "out" / "result.pdf"
    mapping = tuple((0, n) for n in range(1, 6))
    verify_output(checked_after(result, tmp_path), [original], mapping, rewrite_only=True)
    for tamper in (change_first_value, extra_field):
        checked = checked_after(result, tmp_path, tamper)
        with pytest.raises(IsolationError, match="OUTPUT_INVALID"):
            verify_output(checked, [original], mapping, rewrite_only=True)


@pytest.mark.parametrize(
    "claim",
    [
        {"form_digest": "0" * 64},
        {"form": None},
    ],
)
def test_inconsistent_source_form_evidence_is_a_protocol_error(composed, claim):
    original, _, _ = composed
    forged = original.model_copy(update=claim)
    with pytest.raises(IsolationError, match="WORKER_PROTOCOL"):
        verify_output(original, [forged], MAPPING, rewrite_only=False)


def test_source_acroform_flag_must_agree_with_the_evidence(composed):
    original, _, _ = composed
    forged = original.model_copy(
        update={"features": original.features.model_copy(update={"acroform": False})}
    )
    with pytest.raises(IsolationError, match="WORKER_PROTOCOL"):
        verify_output(original, [forged], MAPPING, rewrite_only=False)


def test_transform_must_report_the_planned_form_removals(composed):
    original, _, _ = composed
    outputs = [("result.pdf", MAPPING)]
    report = make_report("0" * 64, [original], outputs, rewrite_only=False)
    assert {r.feature for r in report.removed} >= {"form_actions", "form_fields"}
    versions = original.engine_versions
    check_transform(
        TransformResult(engine_versions=versions, removed=report.removed),
        report,
        [original],
        outputs,
        rewrite_only=False,
    )
    for missing in ("form_actions", "form_fields"):
        partial = tuple(r for r in report.removed if r.feature != missing)
        with pytest.raises(IsolationError, match="OUTPUT_INVALID"):
            check_transform(
                TransformResult(engine_versions=versions, removed=partial),
                report,
                [original],
                outputs,
                rewrite_only=False,
            )
