"""End-to-end acceptance tests for outline and link merge across inputs (#19b.1)."""

import pikepdf

from iceshelf_capture.batch_compose import create_batch_plan, parse_layout
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.batch_planning import MAX_OUTPUTS
from iceshelf_capture.status import run_status
from tests.outline_fixtures import (
    layout_bytes,
    make_many_targeted_outline_pdf,
    make_rich_outline_pdf,
    make_second_input_pdf,
    page_link_destinations,
    read_feature_report,
    walk_outline,
)


def test_plan3_merge_above_outline_bound_drops_outline_and_reports_both_inputs(tmp_path):
    inputs = [make_many_targeted_outline_pdf(tmp_path / f"input-{i}.pdf", 600) for i in range(2)]
    output = tmp_path / "run"
    plan = create_batch_plan(inputs, parse_layout(layout_bytes([["1:1", "2:1"]])))
    apply_batch_plan(plan, inputs, output)

    assert run_status(output).state == "complete"
    with pikepdf.open(output / "result-1.pdf") as pdf:
        assert len(pdf.pages) == 2
        assert "/Outlines" not in pdf.Root
    report = read_feature_report(output)
    assert [(r["feature"], r["input_index"], r["output_file"]) for r in report["removed"]] == [
        ("outline_items", 0, "result-1.pdf"),
        ("outline_items", 1, "result-1.pdf"),
    ]


def test_plan3_many_outputs_verify_without_full_outline_titles(tmp_path):
    count, title_length, output_count = 1024, 200, 42
    assert output_count <= MAX_OUTPUTS
    # Even the titles alone would overflow the old 8 MiB verification response.
    assert count * title_length * output_count > 8 * 1024 * 1024
    source = make_many_targeted_outline_pdf(
        tmp_path / "source.pdf", count, title_length=title_length
    )
    layout = parse_layout(layout_bytes([["1:1"]] + [["1:1+copy"]] * (output_count - 1)))
    plan = create_batch_plan([source], layout)
    output = tmp_path / "run"
    apply_batch_plan(plan, [source], output)

    assert run_status(output).state == "complete"
    assert not read_feature_report(output)["removed"]
    for i in range(1, output_count + 1):
        with pikepdf.open(output / f"result-{i}.pdf") as pdf:
            entries = walk_outline(pdf)
            assert len(entries) == count
            assert all(
                len(title) == title_length and target == 0 for _, title, target, _ in entries
            )


def test_plan3_merge_input2_first_appends_outlines_in_appearance_order(tmp_path):
    """Merged inputs append outlines in first-appearance order with destination isolation."""
    first = make_rich_outline_pdf(tmp_path / "first.pdf")
    second = make_second_input_pdf(tmp_path / "second.pdf")
    output = tmp_path / "run"

    # Input 2 appears first in the layout
    layout = parse_layout(
        layout_bytes([["2:1", "2:2", "1:1", "1:2"]], ["1:3", "1:4", "1:5", "2:3", "2:4"])
    )
    plan = create_batch_plan([first, second], layout)
    apply_batch_plan(plan, [first, second], output)

    assert run_status(output).state == "complete"
    result_path = output / "result-1.pdf"

    with pikepdf.open(result_path) as pdf:
        # Outlines are appended in order of first appearance (input 2, then input 1).
        # In input 2: Zweig B (target page 4) is excluded, so the leaf is dropped and its
        # parent, now childless, cannot stay open (an item without children has no /Count).
        # In input 1: pages 1 and 2 become output page indices 2 and 3.
        assert walk_outline(pdf) == [
            (0, "Zweites Dokument", 0, False),
            (0, "Kapitel Ä – 第一", 2, True),
            (1, "Abschnitt 1.1", 3, False),
        ]

        # Input 2, page 1 (output page 1 / index 0):
        # Links targeted input 2's pages 4 and 3 (both excluded), so both are dead links.
        assert len(page_link_destinations(pdf.pages[0])) == 0

        # Input 1, page 1 (output page 3 / index 2):
        # Links targeted input 1's pages 1 and 2 -> rewritten to output page indices 2 and 3.
        links_inp1 = page_link_destinations(pdf.pages[2])
        assert len(links_inp1) == 2
        # /chap1 points to input 1's page 1 (output index 2) with /XYZ fit params
        assert links_inp1[0][0].objgen == pdf.pages[2].obj.objgen
        assert tuple(links_inp1[0][1:]) == (pikepdf.Name("/XYZ"), 10, 20, 0)
        # sec1.1 points to input 1's page 2 (output index 3) with /FitH fit params
        assert links_inp1[1][0].objgen == pdf.pages[3].obj.objgen
        assert tuple(links_inp1[1][1:]) == (pikepdf.Name("/FitH"), 750)

    report = read_feature_report(output)
    assert report["schema_version"] == "feature-report/5"
    removals = [
        (r["feature"], r["input_index"], r["output_file"], tuple(r.get("output_pages", ())))
        for r in report["removed"]
    ]
    assert ("named_destinations", 0, "result-1.pdf", ()) in removals
    assert ("named_destinations", 1, "result-1.pdf", ()) in removals
    assert ("outline_items", 0, "result-1.pdf", ()) in removals
    assert ("outline_items", 1, "result-1.pdf", ()) in removals
    assert ("dead_links", 1, "result-1.pdf", (1,)) in removals
    assert ("dead_links", 0, "result-1.pdf", (3,)) in removals


def test_plan3_merge_input1_first_appends_outlines_in_appearance_order(tmp_path):
    """Merged inputs append outlines in order; destination names resolve per input."""
    first = make_rich_outline_pdf(tmp_path / "first.pdf")
    second = make_second_input_pdf(tmp_path / "second.pdf")
    output = tmp_path / "run"

    # Input 1 appears first; input 2 includes page 4 so Zweig B survives
    layout = parse_layout(
        layout_bytes([["1:1", "1:2", "2:1", "2:4"]], ["1:3", "1:4", "1:5", "2:2", "2:3"])
    )
    plan = create_batch_plan([first, second], layout)
    apply_batch_plan(plan, [first, second], output)

    assert run_status(output).state == "complete"
    result_path = output / "result-1.pdf"

    with pikepdf.open(result_path) as pdf:
        # Outlines: input 1's outline, followed by input 2's outline
        assert walk_outline(pdf) == [
            (0, "Kapitel Ä – 第一", 0, True),
            (1, "Abschnitt 1.1", 1, False),
            (0, "Zweites Dokument", 2, True),
            (1, "Zweig B", 3, False),
        ]

        # Both inputs use /chap1:
        # In input 1, /chap1 targets input 1 page 1 -> output page index 0
        links_inp1 = page_link_destinations(pdf.pages[0])
        assert links_inp1[0][0].objgen == pdf.pages[0].obj.objgen
        assert tuple(links_inp1[0][1:]) == (pikepdf.Name("/XYZ"), 10, 20, 0)

        # In input 2, /chap1 targets input 2 page 4 -> output page index 3
        links_inp2 = page_link_destinations(pdf.pages[2])
        # Link targeting /chap1 survives; link targeting sec1.1 (page 3) was excluded
        assert len(links_inp2) == 1
        assert links_inp2[0][0].objgen == pdf.pages[3].obj.objgen
        assert tuple(links_inp2[0][1:]) == (pikepdf.Name("/Fit"),)

    report = read_feature_report(output)
    assert report["schema_version"] == "feature-report/5"
    removals = [
        (r["feature"], r["input_index"], r["output_file"], tuple(r.get("output_pages", ())))
        for r in report["removed"]
    ]
    assert ("dead_links", 1, "result-1.pdf", (3,)) in removals
