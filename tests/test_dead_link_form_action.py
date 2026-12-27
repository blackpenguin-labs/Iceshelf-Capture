"""A dead link takes its form action with it (#62).

A link whose action chain counts as a form action (a GoTo to an excluded page followed by a
/Next Hide, or a chain longer than the walk bound) is removed as a dead link. The planned
`page_actions` must not list its page then: Apply used to fail with OUTPUT_INVALID after the
run directory existed instead of completing with `dead_links` recorded.
"""

import json

import pytest
from pikepdf import Array, Dictionary, Name

from iceshelf_capture.diagnostics import error_report
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.status import run_status
from tests.support_matrix_helpers import identity_pdf, prepare


def _hide_link(pdf):
    """Page 2 holds a link that goes to page 1 and then hides a text note."""
    pages = pdf.pages
    note = pdf.make_indirect(
        Dictionary(Type=Name.Annot, Subtype=Name.Text, Rect=Array([50, 50, 60, 60]))
    )
    link = pdf.make_indirect(
        Dictionary(
            Type=Name.Annot,
            Subtype=Name.Link,
            Rect=Array([0, 0, 10, 10]),
            A=Dictionary(
                S=Name.GoTo,
                D=Array([pages[0].obj, Name.Fit]),
                Next=Dictionary(S=Name.Hide, T=note, H=False),
            ),
        )
    )
    pages[1].obj.Annots = Array([link, note])


def _long_chain(pdf):
    """Page 1 holds a link whose GoTo action is followed by 39 more chained GoTo actions."""
    action = None
    for _ in range(40):
        step = Dictionary(S=Name.GoTo, D=Array([pdf.pages[1].obj, Name.Fit]))
        if action is not None:
            step.Next = action
        action = pdf.make_indirect(step)
    link = pdf.make_indirect(
        Dictionary(Type=Name.Annot, Subtype=Name.Link, Rect=Array([0, 0, 9, 9]), A=action)
    )
    pdf.pages[0].obj.Annots = Array([link])


def _apply(tmp_path, operation, change):
    source = identity_pdf(tmp_path / "in.pdf", change=change)
    run = tmp_path / "out"
    try:
        prepare(operation, [source]).apply(run)
    except CaptureError as error:
        report = error_report(error)
        pytest.fail(f"{operation} ended with {report.code} (run directory left: {run.exists()})")
    assert run_status(run).state == "complete"
    return json.loads((run / "features.json").read_text())


def test_control_the_hide_link_completes_when_its_target_page_is_kept(tmp_path):
    _apply(tmp_path, "reorder", _hide_link)


def test_excluding_the_target_page_of_a_goto_hide_link_completes_with_dead_links(tmp_path):
    report = _apply(tmp_path, "exclude", _hide_link)
    assert any(item["feature"] == "dead_links" for item in report["removed"])


def test_a_forty_step_goto_chain_is_recorded_as_a_dead_link_in_a_plain_reorder(tmp_path):
    report = _apply(tmp_path, "reorder", _long_chain)
    dead = [item for item in report["removed"] if item["feature"] == "dead_links"]
    assert [item["output_pages"] for item in dead] == [[3]]  # source page 1, now the last page
