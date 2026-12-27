"""Pure, native-free AcroForm projection: kept fields, renumbering, removals, rejections."""

import subprocess
import sys

import pytest

from iceshelf_capture.errors import CaptureError
from iceshelf_capture.form_planning import plan_form
from iceshelf_capture.models_form import (
    FormEvidence,
    FormField,
    FormResource,
    FormWidget,
    LinkAction,
)
from iceshelf_capture.native_form import form_evidence
from tests.form_helpers import blank, key, sample_form

DIGEST = "d" * 64


def widget(page, position=0, **extra):
    return FormWidget(page=page, position=position, rect=(0.0, 0.0, 10.0, 10.0), **extra)


def field(name, *widgets, field_type="Tx", **extra):
    return FormField(path=(key(name),), field_type=field_type, widgets=widgets, **extra)


def form(*fields, **extra):
    return FormEvidence(fields=fields, **extra)


def names(planned):
    return [f.path[-1] for f in planned.evidence.fields]


def test_planner_does_not_import_pikepdf():
    code = "import sys, iceshelf_capture.form_planning; assert 'pikepdf' not in sys.modules"
    assert subprocess.run([sys.executable, "-I", "-c", code], check=False).returncode == 0


def test_plain_inputs_and_unreferenced_forms_give_empty_evidence():
    planned = plan_form([FormEvidence()], [(0, 1), (0, 2)])
    assert planned == (FormEvidence(), frozenset(), frozenset(), frozenset())
    source = form(field("a", widget(2)), field("b"))
    planned = plan_form([source], [(0, 1)])
    assert planned.evidence == FormEvidence()
    assert planned.form_fields == {0} and planned.form_actions == frozenset()


def test_whole_extracted_document_keeps_everything_but_hidden_fields():
    with sample_form(blank()) as pdf:
        source = form_evidence(pdf)
    planned = plan_form([source], [(0, 1), (0, 2), (0, 3)])
    assert planned.evidence.fields == source.fields[:4]
    assert planned.evidence.resources == source.resources
    assert planned.form_fields == {0} and planned.form_actions == frozenset()


def test_kept_fields_follow_first_appearance_then_source_order():
    first = form(field("a", widget(1)), field("b", widget(2)), field("c", widget(1, 1)))
    second = form(field("d", widget(1)))
    planned = plan_form([first, second], [(1, 1), (0, 1), (0, 2)])
    assert names(planned) == [key("d"), key("a"), key("b"), key("c")]
    assert [w.page for f in planned.evidence.fields for w in f.widgets] == [1, 2, 3, 2]
    assert planned.form_fields == frozenset()


def test_widgets_follow_output_pages_and_keep_page_positions():
    source = form(field("a", widget(1), widget(2), widget(2, 1)), field("b", widget(3)))
    planned = plan_form([source], [(0, 3), (0, 2), (0, 1)])
    a, b = planned.evidence.fields
    assert [(w.page, w.position) for w in a.widgets] == [(2, 0), (2, 1), (3, 0)]
    assert [w.page for w in b.widgets] == [1]


def test_partial_pages_keep_the_widgets_of_kept_pages_only():
    source = form(field("a", widget(1), widget(2)), field("b", widget(2, 1)))
    planned = plan_form([source], [(0, 2)])
    a, b = planned.evidence.fields
    assert [w.page for w in a.widgets] == [1] and [w.position for w in b.widgets] == [1]
    assert planned.form_fields == frozenset()


def test_goto_is_remapped_to_the_first_occurrence_or_dropped():
    source = form(
        field("a", widget(1, goto=2)),
        field("b", widget(2, goto=1)),
        field("c", widget(3, goto=4)),
    )
    planned = plan_form([source], [(0, 3), (0, 2), (0, 1), (0, 4)])
    assert [w.goto for f in planned.evidence.fields for w in f.widgets] == [2, 3, 4]
    assert planned.form_actions == frozenset()
    dropped = plan_form([source], [(0, 1)])
    assert dropped.evidence.fields[0].widgets[0].goto is None
    assert dropped.form_actions == {0}


def test_removals_for_actions_and_calculation_order():
    for source in (
        form(field("a", widget(1, actions=True))),
        form(field("a", widget(1), actions=True)),
        form(field("a", widget(1)), calculation_order=True),
    ):
        planned = plan_form([source, form(field("z", widget(1)))], [(0, 1), (1, 1)])
        assert planned.form_actions == {0}
        assert not any(f.actions or w.actions for f in planned.evidence.fields for w in f.widgets)
        assert not planned.evidence.calculation_order
    # Actions of a field that is not kept are not removals of this output.
    gone = form(field("a", widget(2, actions=True), actions=True), field("b", widget(1)))
    assert plan_form([gone], [(0, 1)]).form_actions == frozenset()


def test_merge_without_collisions_merges_resources_and_agreeing_flags():
    one = form(
        field("a", widget(1)),
        need_appearances=True,
        resources=(FormResource(category="/Font", name="/Helv", digest=DIGEST),),
    )
    two = form(
        field("b", widget(1)),
        need_appearances=True,
        resources=(
            FormResource(category="/Font", name="/Helv", digest=DIGEST),
            FormResource(category="/Font", name="/Zadb", digest="e" * 64),
        ),
    )
    planned = plan_form([one, two], [(0, 1), (1, 1)])
    assert names(planned) == [key("a"), key("b")]
    assert planned.evidence.need_appearances
    assert [r.name for r in planned.evidence.resources] == ["/Helv", "/Zadb"]
    # An input that contributes no field does not take part in the agreement.
    other = form(field("c", widget(2)), need_appearances=False)
    assert plan_form([one, other], [(0, 1), (1, 1)]).evidence.need_appearances


def test_copy_across_two_outputs_is_fine():
    source = form(field("a", widget(1)))
    first, second = plan_form([source], [(0, 1)]), plan_form([source], [(0, 1), (0, 2)])
    assert first.evidence == second.evidence and names(first) == [key("a")]


def test_rule_1_page_with_widgets_occurring_twice():
    source = form(field("a", widget(1)))
    with pytest.raises(CaptureError, match=r"Page 1 of input 1 .* more than once"):
        plan_form([source], [(0, 1), (0, 2), (0, 1)])
    plan_form([source], [(0, 2), (0, 2)])  # a page without widgets may repeat


def test_rule_2_deskew_on_a_page_with_widgets():
    source = form(field("a", widget(1)))
    with pytest.raises(CaptureError, match=r"cannot be deskewed"):
        plan_form([source], [(0, 1), (0, 2)], frozenset({(0, 1)}))
    plan_form([source], [(0, 1), (0, 2)], frozenset({(0, 2)}))


def test_rule_3_colliding_root_names_including_prefixes_and_self_merges():
    one = form(field("a", widget(1)))
    prefix = form(
        FormField(path=(key("a"), key("b")), field_type="Tx", widgets=(widget(1),)),
    )
    for inputs, mapping in (
        ([one, form(field("a", widget(1)))], [(0, 1), (1, 1)]),
        ([one, prefix], [(0, 1), (1, 1)]),
        ([one, one], [(0, 1), (1, 1)]),
    ):
        with pytest.raises(CaptureError, match=r"Input 1 and input 2 .* same name"):
            plan_form(inputs, mapping)
    # Colliding names that are not kept do not collide.
    assert names(plan_form([one, prefix], [(0, 1), (1, 2)])) == [key("a")]


def test_rule_4_button_groups_are_not_split():
    group = form(field("g", widget(1), widget(2), field_type="Btn"))
    with pytest.raises(CaptureError, match=r"cannot be split"):
        plan_form([group], [(0, 1)])
    assert len(plan_form([group], [(0, 2), (0, 1)]).evidence.fields) == 1
    assert plan_form([group], [(0, 3)]).form_fields == {0}
    text = form(field("t", widget(1), widget(2)))
    assert len(plan_form([text], [(0, 1)]).evidence.fields[0].widgets) == 1


def test_rule_4b_button_options_stay_aligned_with_widget_order():
    group = form(field("g", widget(2), widget(1), field_type="Btn", options_digest=DIGEST))
    with pytest.raises(CaptureError, match=r"widget order"):
        plan_form([group], [(0, 1), (0, 2)])
    assert len(plan_form([group], [(0, 2), (0, 1)]).evidence.fields[0].widgets) == 2


def test_rule_5_need_appearances_and_resources_must_agree():
    one = form(field("a", widget(1)), need_appearances=True)
    two = form(field("b", widget(1)))
    with pytest.raises(CaptureError, match=r"NeedAppearances"):
        plan_form([one, two], [(0, 1), (1, 1)])
    base = (FormResource(category="/Font", name="/Helv", digest=DIGEST),)
    changed = (FormResource(category="/Font", name="/Helv", digest="e" * 64),)
    with pytest.raises(CaptureError, match=r"category /Font differently"):
        plan_form(
            [
                form(field("a", widget(1)), resources=base),
                form(field("b", widget(1)), resources=changed),
            ],
            [(0, 1), (1, 1)],
        )


def test_rule_5b_a_resource_category_is_a_dictionary_or_a_single_value_in_all_inputs():
    named = (FormResource(category="/Font", name="/Helv", digest=DIGEST),)
    plain = (FormResource(category="/Font", name="", digest=DIGEST),)
    with pytest.raises(CaptureError, match=r"both as a dictionary and as a single value"):
        plan_form(
            [
                form(field("a", widget(1)), resources=named),
                form(field("b", widget(1)), resources=plain),
            ],
            [(0, 1), (1, 1)],
        )


def test_rule_6_unreadable_evidence():
    ok = form(field("a", widget(1)))
    with pytest.raises(CaptureError, match=r"input 2 are malformed"):
        plan_form([ok, None], [(0, 1), (1, 1)])
    # An input that does not appear in the output is not consulted.
    assert names(plan_form([ok, None], [(0, 1)])) == [key("a")]


def test_a_link_action_follows_its_link_and_goes_with_a_dead_one():
    acting = tuple(LinkAction(page=1, position=k) for k in (0, 1, 2))
    source, links = form(link_actions=acting), (((3,), (2,), (), (2,)), (), ())
    both = plan_form([source], [(0, 2), (0, 1)], links=[links])
    assert both.evidence.link_actions == (
        LinkAction(page=2, position=0),
        LinkAction(page=2, position=1),
    )
    assert both.form_actions == both.stripped_pages == frozenset()
    with_form = form(field("a", widget(2)), link_actions=acting[:1])
    planned = plan_form([with_form], [(0, 2), (0, 1)], links=[links])
    assert planned.form_actions == planned.stripped_pages == frozenset()  # only the dead link
    planned = plan_form([with_form], [(0, 1), (0, 2), (0, 3)], links=[links])
    assert planned.form_actions == {0} and planned.stripped_pages == {1}
    assert planned.evidence.link_actions == ()


def test_link_actions_are_ascending_and_unique():
    with pytest.raises(ValueError, match="link actions"):
        form(link_actions=(LinkAction(page=1, position=1), LinkAction(page=1, position=0)))
