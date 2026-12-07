"""Pure outline remapping (#19b.1) and bounded named-destination resolution."""

import pikepdf
import pytest
from pikepdf import Array, Dictionary, Name, String
from pydantic import TypeAdapter, ValidationError

from iceshelf_capture.models_outline import (
    MAX_OUTLINE_ENTRIES,
    Outline,
    OutlineEntry,
    normalize_view,
    outline_digest,
)
from iceshelf_capture.native_features import MAX_GRAPH_NODES, _TraversalLimit
from iceshelf_capture.native_outline import destination_resolver
from iceshelf_capture.outline_planning import plan_outline


def e(depth, title, target=None, open=False, view=None, action=False):
    if view is None:
        view = () if target is None else ("/Fit",)
    return OutlineEntry(
        depth=depth, title=title, target=target, open=open, view=view, action=action
    )


CHAPTERS = (e(0, "A", 1, open=True), e(1, "A.1", 2), e(1, "A.2", 3), e(0, "B", 4))


def test_identity_mapping_keeps_everything():
    plan = plan_outline([CHAPTERS], [(0, n) for n in (1, 2, 3, 4)])
    assert plan.entries == CHAPTERS
    assert plan.origins == ((0, 0), (0, 1), (0, 2), (0, 3))
    assert plan.lost == frozenset()


def test_reorder_remaps_targets_and_keeps_order_and_open_state():
    plan = plan_outline([CHAPTERS], [(0, 4), (0, 3), (0, 2), (0, 1)])
    assert [(x.title, x.target) for x in plan.entries] == [
        ("A", 4),
        ("A.1", 3),
        ("A.2", 2),
        ("B", 1),
    ]
    assert plan.entries[0].open is True
    assert not plan.lost


def test_excluded_parent_with_surviving_child_becomes_title_only():
    plan = plan_outline([CHAPTERS], [(0, 2), (0, 4)])
    assert [(x.depth, x.title, x.target) for x in plan.entries] == [
        (0, "A", None),
        (1, "A.1", 1),
        (0, "B", 2),
    ]
    assert plan.origins == ((0, 0), (0, 1), (0, 3))
    assert plan.lost == frozenset({0})


def test_leaf_without_surviving_target_is_dropped():
    plan = plan_outline([CHAPTERS], [(0, 1), (0, 2), (0, 4)])
    assert [x.title for x in plan.entries] == ["A", "A.1", "B"]
    assert plan.lost == {0}


def test_whole_subtree_without_targets_is_dropped():
    plan = plan_outline([CHAPTERS], [(0, 4)])
    assert [(x.title, x.target) for x in plan.entries] == [("B", 1)]


def test_title_only_source_items_survive_only_with_descendants():
    outline = (e(0, "Part"), e(1, "x", 1), e(0, "Note"), e(0, "Action"))
    plan = plan_outline([outline], [(0, 1)])
    assert [(x.title, x.target) for x in plan.entries] == [("Part", None), ("x", 1)]
    # The dropped title-only leaves count as a loss.
    assert plan.lost == {0}
    plan = plan_outline([(e(0, "Part"), e(1, "x", 1))], [(0, 1)])
    assert not plan.lost


def test_only_entries_with_surviving_children_stay_open():
    outline = (e(0, "A", 1, open=True), e(1, "A.1", 2), e(0, "B", 3, open=True))
    plan = plan_outline([outline], [(0, 1), (0, 3)])
    assert [(x.title, x.open) for x in plan.entries] == [("A", False), ("B", False)]
    plan = plan_outline([outline], [(0, 1), (0, 2)])
    assert [(x.title, x.open) for x in plan.entries] == [("A", True), ("A.1", False)]


def test_views_follow_targets_and_actions_never_transfer():
    xyz = ("/XYZ", "10", "20.5", None)
    outline = (
        e(0, "A", 1, view=xyz, action=True),
        e(1, "A.1", 2),
        e(0, "Link", None, action=True),
        e(1, "x", 3),
    )
    plan = plan_outline([outline], [(0, 1), (0, 2), (0, 3)])
    assert [(x.view, x.action) for x in plan.entries] == [
        (xyz, False),
        (("/Fit",), False),
        ((), False),
        (("/Fit",), False),
    ]
    # Stripping an action from a kept entry is a loss.
    assert plan.lost == {0}
    plan = plan_outline([outline[1:2]], [(0, 2)])
    assert not plan.lost
    # A detargeted entry loses its view.
    plan = plan_outline([(e(0, "P", 1, view=xyz), e(1, "c", 2))], [(0, 2)])
    assert plan.entries[0].target is None and plan.entries[0].view == ()


def test_merge_above_the_entry_bound_drops_the_outline_and_reports_every_input():
    many = tuple(e(0, str(k), 1) for k in range(600))
    plan = plan_outline([many, many, ()], [(0, 1), (1, 1), (2, 1)])
    assert plan.entries == () and plan.origins == ()
    assert plan.lost == {0, 1}
    half = MAX_OUTLINE_ENTRIES // 2
    exact = tuple(e(0, str(k), 1) for k in range(half))
    plan = plan_outline([exact, exact], [(0, 1), (1, 1)])
    assert len(plan.entries) == MAX_OUTLINE_ENTRIES and not plan.lost


@pytest.mark.parametrize(
    ("mode", "params", "expected"),
    [
        ("/XYZ", (10, None, 0), ("/XYZ", "10", None, "0")),
        ("/FitH", (750,), ("/FitH", "750")),
        ("/XYZ", (0.1, 1.23456, -0.0), ("/XYZ", "0.1", "1.2346", "0")),
        ("/Fit", (), ("/Fit",)),
        ("/XYZ", (True,), None),
        ("/XYZ", ("x",), None),
        ("/XYZ", (10**9,), None),
        ("/XYZ", (float("nan"),), None),
        ("XYZ", (), None),
        ("/XYZ", (1, 2, 3, 4, 5), None),
    ],
)
def test_normalize_view(mode, params, expected):
    assert normalize_view(mode, params) == expected


def test_digest_is_order_sensitive_and_marks_unreadable_outlines():
    a, b = e(0, "A", 1), e(0, "B", 2)
    assert outline_digest((a, b)) != outline_digest((b, a))
    assert outline_digest(()) != outline_digest((a,))
    assert outline_digest(None) is None


def test_view_requires_a_target():
    with pytest.raises(ValidationError):
        OutlineEntry(depth=0, title="x", view=("/Fit",))
    with pytest.raises(ValidationError):
        OutlineEntry(depth=0, title="x", target=1)
    with pytest.raises(ValidationError):
        OutlineEntry(depth=0, title="x", target=1, view=("/XYZ", "1e5"))


def test_copies_target_the_first_occurrence():
    plan = plan_outline([CHAPTERS], [(0, 1), (0, 2), (0, 1), (0, 3), (0, 4)])
    assert [x.target for x in plan.entries] == [1, 2, 4, 5]


def test_merge_appends_inputs_in_first_appearance_order():
    other = (e(0, "Z", 1),)
    plan = plan_outline([CHAPTERS, other], [(1, 1), (0, 1), (0, 2), (0, 3), (0, 4)])
    assert [(x.title, x.target) for x in plan.entries] == [
        ("Z", 1),
        ("A", 2),
        ("A.1", 3),
        ("A.2", 4),
        ("B", 5),
    ]
    assert plan.origins[0] == (1, 0)


def test_unreadable_or_absent_outlines_and_unused_inputs_are_skipped():
    plan = plan_outline([None, (), CHAPTERS], [(0, 1), (1, 1)])
    assert plan.entries == () and not plan.lost


def test_split_reports_loss_per_output():
    first = plan_outline([CHAPTERS], [(0, 1), (0, 2)])
    second = plan_outline([CHAPTERS], [(0, 3), (0, 4)])
    assert [x.title for x in first.entries] == ["A", "A.1"]
    assert [(x.title, x.target) for x in second.entries] == [
        ("A", None),
        ("A.2", 1),
        ("B", 2),
    ]
    assert first.lost == second.lost == {0}


def test_planned_output_is_a_valid_outline():
    deep = tuple(e(d, str(d), 1 if d == 31 else 2) for d in range(32))
    plan = plan_outline([deep], [(0, 1)])
    assert len(plan.entries) == 32
    assert plan.entries[0].target is None and plan.entries[-1].target == 1
    TypeAdapter(Outline).validate_python(plan.entries)


@pytest.mark.parametrize(
    "entries",
    [(e(1, "x"),), (e(0, "x"), e(2, "y")), tuple(e(0, "x") for _ in range(1025))],
)
def test_outline_shape_is_validated(entries):
    with pytest.raises(ValidationError):
        TypeAdapter(Outline).validate_python(entries)


def test_entry_bounds():
    with pytest.raises(ValidationError):
        e(32, "x")
    with pytest.raises(ValidationError):
        e(0, "x" * 257)
    with pytest.raises(ValidationError):
        e(0, "x", 0)


def _pdf(pages=2):
    pdf = pikepdf.new()
    for _ in range(pages):
        pdf.add_blank_page()
    return pdf


def test_resolver_reads_legacy_dests_and_name_trees():
    pdf = _pdf()
    first, second = pdf.pages[0].obj, pdf.pages[1].obj
    pdf.Root.Dests = Dictionary(old=Array([first, Name.Fit]))
    leaf = pdf.make_indirect(
        Dictionary(Names=Array([String("new"), Dictionary(D=Array([second, Name.Fit]))]))
    )
    pdf.Root.Names = Dictionary(Dests=Dictionary(Kids=Array([leaf])))
    resolve = destination_resolver(pdf)
    assert resolve(Name("/old"))[0].objgen == first.objgen
    assert resolve(String("new"))[0].objgen == second.objgen
    explicit = Array([second, Name.Fit])
    assert resolve(explicit) is explicit
    assert resolve(Name("/missing")) is None
    assert resolve(String("missing")) is None
    assert resolve(String("old")) is None  # name tree and legacy keys never mix
    assert resolve(pikepdf.Dictionary()) is None


def test_resolver_marks_cyclic_or_oversized_trees_unknown():
    pdf = _pdf()
    node = pdf.make_indirect(Dictionary())
    node.Kids = Array([node])
    pdf.Root.Names = Dictionary(Dests=node)
    resolve = destination_resolver(pdf)
    # A cycle alone is skipped by the bounded walk; explicit arrays still resolve.
    assert resolve(String("x")) is None
    pdf.Root.Names = Dictionary(
        Dests=Dictionary(Kids=Array([Dictionary() for _ in range(MAX_GRAPH_NODES + 1)]))
    )
    resolve = destination_resolver(pdf)
    with pytest.raises(_TraversalLimit):
        resolve(String("x"))
    explicit = Array([pdf.pages[0].obj])
    assert resolve(explicit) is explicit
