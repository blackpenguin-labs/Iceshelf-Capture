"""An outline target that the bounded name lookup cannot decide is a recorded loss (#63).

A /Names array over the traversal bound leaves every named destination undecided. The entry
stays as a title, and `outline_items` names the input, as docs/pdf-support.md describes.
"""

import json

import pikepdf
import pytest
from pikepdf import Array, Dictionary, Name, String

from tests.support_matrix_helpers import identity_pdf, prepare


def _named_outline(pairs):
    """Entry "chapter" targets the name "chapter" (page 1), stored first among `pairs` pairs."""

    def change(pdf):
        p = pdf.pages
        names = [String("chapter"), Array([p[0].obj, Name.Fit])]
        for k in range(pairs - 1):
            names += [String(f"n{k:06d}"), Array([p[2].obj, Name.Fit])]
        pdf.Root.Names = Dictionary(Dests=Dictionary(Names=Array(names)))
        root = pdf.make_indirect(Dictionary(Type=Name.Outlines))
        chapter = pdf.make_indirect(
            Dictionary(Title=String("chapter"), Parent=root, Dest=String("chapter"))
        )
        child = pdf.make_indirect(
            Dictionary(Title=String("section"), Parent=chapter, Dest=Array([p[1].obj, Name.Fit]))
        )
        chapter.First = chapter.Last = child
        chapter.Count = 1
        root.First = root.Last = chapter
        root.Count = 2
        pdf.Root.Outlines = root

    return change


def _chapter_state(tmp_path, pairs):
    source = identity_pdf(tmp_path / f"names_{pairs}.pdf", change=_named_outline(pairs))
    run = tmp_path / "out"
    prepare("reorder", [source]).apply(run)
    assert (run / "COMPLETE").exists()
    with pikepdf.open(run / "result.pdf") as pdf:
        pages = {page.obj.objgen: number for number, page in enumerate(pdf.pages, 1)}
        chapter = pdf.Root.Outlines.First
        assert str(chapter.Title) == "chapter"
        # A kept target is an explicit page destination or a name that still resolves.
        kept = "/Dest" in chapter or "/A" in chapter
        destination = chapter.get("/Dest")
        if isinstance(destination, pikepdf.Array):
            kept = destination[0].objgen in pages
    report = json.loads((run / "features.json").read_text())
    recorded = [
        r for r in report.get("removed", []) if r["feature"] in ("outline_items", "outlines")
    ]
    return kept, recorded


def test_control_a_name_tree_at_the_bound_keeps_the_target(tmp_path):
    kept, _ = _chapter_state(tmp_path, 4096)
    assert kept


@pytest.mark.parametrize("pairs", [4097])
def test_an_outline_target_is_kept_or_its_loss_is_recorded(tmp_path, pairs):
    kept, recorded = _chapter_state(tmp_path, pairs)
    assert kept or recorded, (
        f"with {pairs} name pairs the entry lost its target and features.json records no "
        "outline_items removal"
    )
