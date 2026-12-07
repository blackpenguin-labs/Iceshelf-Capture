"""End-to-end acceptance tests for outline and named-destination link preservation (#19b.1)."""

from decimal import Decimal

import pikepdf
import pytest

from iceshelf_capture.batch_compose import create_batch_plan, parse_layout
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.execution import apply_plan
from iceshelf_capture.planning import create_plan
from iceshelf_capture.status import run_status
from tests.outline_fixtures import (
    add_outline_item,
    layout_bytes,
    make_blank_pdf,
    make_clean_outline_pdf,
    make_cyclic_outline_pdf,
    make_deep_outline_pdf,
    make_long_title_outline_pdf,
    make_oversized_outline_pdf,
    make_rich_outline_pdf,
    page_link_destinations,
    read_feature_report,
    walk_outline,
    wire_outline_level,
)


def test_kept_outline_action_is_stripped_and_destinations_are_normalized(tmp_path):
    source = tmp_path / "source.pdf"
    with make_blank_pdf(1) as pdf:
        dest = pikepdf.Array(
            [pdf.pages[0].obj, pikepdf.Name.XYZ, Decimal("1.234567"), Decimal("20.543219"), 0]
        )
        item = add_outline_item(
            pdf,
            "Kept target",
            dest=dest,
            action=pikepdf.Dictionary(
                S=pikepdf.Name.URI, URI=pikepdf.String("https://example.org")
            ),
        )
        root = pdf.make_indirect(pikepdf.Dictionary(Type=pikepdf.Name.Outlines, Count=1))
        wire_outline_level([item], root)
        pdf.Root.Outlines = root
        pdf.pages[0].obj.Annots = pikepdf.Array(
            [
                pikepdf.Dictionary(
                    Subtype=pikepdf.Name.Link, Rect=pikepdf.Array([0, 0, 10, 10]), Dest=dest
                )
            ]
        )
        pdf.save(source, fix_metadata_version=False)
    output = tmp_path / "run"
    apply_plan(create_plan(source, order=(1,)), source, output)

    assert run_status(output).state == "complete"
    with pikepdf.open(output / "result.pdf") as pdf:
        item = pdf.Root.Outlines.First
        assert walk_outline(pdf) == [(0, "Kept target", 0, False)]
        assert "/A" not in item
        # The rebuilt outline destination is normalized; an explicit link keeps its tail.
        normalized = (pikepdf.Name.XYZ, Decimal("1.2346"), Decimal("20.5432"), 0)
        assert tuple(item.Dest[1:]) == normalized
        link = page_link_destinations(pdf.pages[0])[0]
        assert tuple(link[1:]) == (pikepdf.Name.XYZ, Decimal("1.234567"), Decimal("20.543219"), 0)
    assert [r["feature"] for r in read_feature_report(output)["removed"]] == ["outline_items"]


def test_plan1_keeps_outlines_and_named_destinations_untouched(tmp_path):
    """plan/1 rotation-only rewrite preserves outlines and named destinations untouched."""
    source = make_rich_outline_pdf(tmp_path / "source.pdf")
    output = tmp_path / "run"
    plan = create_plan(source, ((1, 90),))
    assert plan.schema_version == "plan/1"
    apply_plan(plan, source, output)

    assert run_status(output).state == "complete"
    result_path = output / "result.pdf"

    with pikepdf.open(result_path) as pdf:
        assert "/Outlines" in pdf.Root
        assert "/Dests" in pdf.Root
        assert "/Names" in pdf.Root and "/Dests" in pdf.Root.Names
        # Preserves all original outline entries in plan/1
        entries = walk_outline(pdf)
        assert len(entries) == 8
        assert entries[0] == (0, "Kapitel Ä – 第一", 0, True)
        assert entries[1] == (1, "Abschnitt 1.1", 1, False)
        assert entries[2] == (1, "Abschnitt 1.2", 2, False)
        assert entries[3] == (0, "Kapitel 2", 3, False)
        assert entries[4] == (1, "Abschnitt 2.1", 4, False)
        assert entries[5] == (1, "External Doc", None, False)
        assert entries[6] == (0, "Script Entry", None, False)
        assert entries[7] == (0, "Anhang", None, False)

    report = read_feature_report(output)
    removed_features = {r["feature"] for r in report["removed"]}
    assert "outlines" not in removed_features
    assert "outline_items" not in removed_features
    assert "named_destinations" not in removed_features


def test_plan2_reorder_preserves_outline_and_rewrites_named_links(tmp_path):
    """plan/2 reorder remaps outline entries, rewrites named links, and reports losses."""
    source = make_rich_outline_pdf(tmp_path / "source.pdf")
    output = tmp_path / "run"
    plan = create_plan(source, order=(5, 4, 3, 2, 1))
    assert plan.schema_version == "plan/2"
    apply_plan(plan, source, output)

    assert run_status(output).state == "complete"
    result_path = output / "result.pdf"

    with pikepdf.open(result_path) as pdf:
        # Document name tree is not transferred to the derivative
        assert "/Dests" not in pdf.Root
        if "/Names" in pdf.Root:
            assert "/Dests" not in pdf.Root.Names

        # Rebuilt outline: entries target remapped output page indices;
        # non-GoTo leaf actions (URI/JavaScript) and title-only leaves are dropped.
        assert walk_outline(pdf) == [
            (0, "Kapitel Ä – 第一", 4, True),
            (1, "Abschnitt 1.1", 3, False),
            (1, "Abschnitt 1.2", 2, False),
            (0, "Kapitel 2", 1, False),
            (1, "Abschnitt 2.1", 0, False),
        ]

        # Check explicit links on output page 5 (source page 1)
        links = page_link_destinations(pdf.pages[4])
        # 4 surviving named links rewritten to explicit arrays; 2 unresolvable links removed
        assert len(links) == 4
        # Link 1 (/chap1 -> source page 1, now output page 5)
        assert links[0][0].objgen == pdf.pages[4].obj.objgen
        assert tuple(links[0][1:]) == (pikepdf.Name("/XYZ"), 10, 20, 0)
        # Link 2 (sec1.1 -> source page 2, now output page 4)
        assert links[1][0].objgen == pdf.pages[3].obj.objgen
        assert tuple(links[1][1:]) == (pikepdf.Name("/FitH"), 750)
        # Link 3 (sec1.2 -> source page 3, now output page 3)
        assert links[2][0].objgen == pdf.pages[2].obj.objgen
        assert tuple(links[2][1:]) == (pikepdf.Name("/Fit"),)
        # Link 4 (/sec2.1 -> source page 5, now output page 1)
        assert links[3][0].objgen == pdf.pages[0].obj.objgen
        assert tuple(links[3][1:]) == (pikepdf.Name("/FitV"), 100)

    report = read_feature_report(output)
    assert report["schema_version"] == "feature-report/5"
    removals = [
        (r["feature"], r["input_index"], r["output_file"], tuple(r.get("output_pages", ())))
        for r in report["removed"]
    ]
    assert ("outline_items", 0, "result.pdf", ()) in removals
    assert ("named_destinations", 0, "result.pdf", ()) in removals
    assert ("dead_links", 0, "result.pdf", (5,)) in removals


def test_plan2_fully_transferred_outline_reports_no_outline_removals(tmp_path):
    """When all outline entries survive with targets intact, no outline removal is recorded."""
    source = make_clean_outline_pdf(tmp_path / "source.pdf")
    output = tmp_path / "run"
    plan = create_plan(source, order=(4, 3, 2, 1))
    apply_plan(plan, source, output)

    assert run_status(output).state == "complete"
    result_path = output / "result.pdf"

    with pikepdf.open(result_path) as pdf:
        assert walk_outline(pdf) == [
            (0, "Kapitel 1", 3, True),
            (1, "Abschnitt 1.1", 2, False),
            (0, "Kapitel 2", 1, False),
            (1, "Abschnitt 2.1", 0, False),
        ]

    report = read_feature_report(output)
    assert report["schema_version"] == "feature-report/5"
    removed_features = {r["feature"] for r in report["removed"]}
    assert "outlines" not in removed_features
    assert "outline_items" not in removed_features


def test_plan2_exclude_detargets_parent_with_surviving_child(tmp_path):
    """An outline entry whose target is excluded keeps only its title if a descendant stays."""
    source = make_rich_outline_pdf(tmp_path / "source.pdf", include_links=False)
    output = tmp_path / "run"
    # Exclude page 1: surviving pages are 2, 3, 4, 5 (indices 0, 1, 2, 3)
    plan = create_plan(source, exclusions=((1, "omit"),))
    apply_plan(plan, source, output)

    assert run_status(output).state == "complete"
    result_path = output / "result.pdf"

    with pikepdf.open(result_path) as pdf:
        # Kapitel Ä – 第一 has page 1 excluded; children stay -> target becomes None (title-only)
        assert walk_outline(pdf) == [
            (0, "Kapitel Ä – 第一", None, True),
            (1, "Abschnitt 1.1", 0, False),
            (1, "Abschnitt 1.2", 1, False),
            (0, "Kapitel 2", 2, False),
            (1, "Abschnitt 2.1", 3, False),
        ]

    report = read_feature_report(output)
    assert report["schema_version"] == "feature-report/5"
    removals = [(r["feature"], r["input_index"], r["output_file"]) for r in report["removed"]]
    assert ("outline_items", 0, "result.pdf") in removals


def test_plan3_split_across_outputs_remaps_and_reports_per_output(tmp_path):
    """Splitting into outputs remaps outline entries and records per-output losses."""
    source = make_rich_outline_pdf(tmp_path / "source.pdf")
    output = tmp_path / "run"
    layout = parse_layout(
        b'{"schema_version":"layout/1","outputs":['
        b'{"pages":["1:1","1:2"]},'
        b'{"pages":["1:3","1:4","1:5"]}'
        b"]}"
    )
    plan = create_batch_plan([source], layout)
    apply_batch_plan(plan, [source], output)

    assert run_status(output).state == "complete"

    # result-1.pdf has source pages 1 and 2
    with pikepdf.open(output / "result-1.pdf") as pdf:
        assert walk_outline(pdf) == [
            (0, "Kapitel Ä – 第一", 0, True),
            (1, "Abschnitt 1.1", 1, False),
        ]
        # On page 1, links to pages 1 and 2 survive; links to pages 3 and 5 are dead
        links = page_link_destinations(pdf.pages[0])
        assert len(links) == 2
        assert links[0][0].objgen == pdf.pages[0].obj.objgen
        assert links[1][0].objgen == pdf.pages[1].obj.objgen

    # result-2.pdf has source pages 3, 4, 5
    with pikepdf.open(output / "result-2.pdf") as pdf:
        # Kapitel Ä – 第一 becomes title-only: page 1 is in output 1, but child 1.2 is here
        assert walk_outline(pdf) == [
            (0, "Kapitel Ä – 第一", None, True),
            (1, "Abschnitt 1.2", 0, False),
            (0, "Kapitel 2", 1, False),
            (1, "Abschnitt 2.1", 2, False),
        ]

    report = read_feature_report(output)
    assert report["schema_version"] == "feature-report/5"
    removals = [
        (r["feature"], r["input_index"], r["output_file"], tuple(r.get("output_pages", ())))
        for r in report["removed"]
    ]
    assert ("outline_items", 0, "result-1.pdf", ()) in removals
    assert ("outline_items", 0, "result-2.pdf", ()) in removals
    # Dead links on output 1 page 1 (links to 3, 5, and unresolvable names)
    assert ("dead_links", 0, "result-1.pdf", (1,)) in removals


def test_plan3_copied_page_outline_targets_first_occurrence(tmp_path):
    """When a page is copied, outline targets first occurrence, dead links report on each copy."""
    source = make_rich_outline_pdf(tmp_path / "source.pdf")
    output = tmp_path / "run"
    # Layout copies page 1: pages 1, 2, and 1+copy
    layout = parse_layout(layout_bytes([["1:1", "1:2", "1:1+copy"]], ["1:3", "1:4", "1:5"]))
    plan = create_batch_plan([source], layout)
    apply_batch_plan(plan, [source], output)

    assert run_status(output).state == "complete"
    result_path = output / "result-1.pdf"

    with pikepdf.open(result_path) as pdf:
        # Outline entry for page 1 targets output page index 0 (first occurrence), not 2
        assert walk_outline(pdf) == [
            (0, "Kapitel Ä – 第一", 0, True),
            (1, "Abschnitt 1.1", 1, False),
        ]
        # Links on page 1 (index 0) and copy (index 2) point to first occurrence
        links_p0 = page_link_destinations(pdf.pages[0])
        links_p2 = page_link_destinations(pdf.pages[2])
        assert len(links_p0) == 2
        assert len(links_p2) == 2
        assert links_p0[0][0].objgen == pdf.pages[0].obj.objgen
        assert links_p2[0][0].objgen == pdf.pages[0].obj.objgen

    report = read_feature_report(output)
    assert report["schema_version"] == "feature-report/5"
    removals = [
        (r["feature"], r["input_index"], r["output_file"], tuple(r.get("output_pages", ())))
        for r in report["removed"]
    ]
    # Dead links reported on both page 1 and copied page 3
    assert ("dead_links", 0, "result-1.pdf", (1, 3)) in removals


@pytest.mark.parametrize(
    ("builder", "expected_variant"),
    [
        (make_cyclic_outline_pdf, "cycle"),
        (make_oversized_outline_pdf, "1100_items"),
        (make_deep_outline_pdf, "depth_33"),
        (make_long_title_outline_pdf, "title_300"),
    ],
)
def test_unreadable_outline_variants_fail_closed_and_report_removal(
    tmp_path, builder, expected_variant
):
    """Unreadable outlines fail closed: dropped whole and reported as outlines removal."""
    source = builder(tmp_path / f"unreadable_{expected_variant}.pdf")
    output = tmp_path / "run"
    plan = create_plan(source, order=(1,))
    apply_plan(plan, source, output)

    assert run_status(output).state == "complete"
    result_path = output / "result.pdf"

    with pikepdf.open(result_path) as pdf:
        assert "/Outlines" not in pdf.Root

    report = read_feature_report(output)
    assert report["schema_version"] == "feature-report/5"
    removals = [(r["feature"], r["input_index"], r["output_file"]) for r in report["removed"]]
    assert ("outlines", 0, "result.pdf") in removals
    # Dropped whole: outline_items must NOT be reported
    assert ("outline_items", 0, "result.pdf") not in removals
