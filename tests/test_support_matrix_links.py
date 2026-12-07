"""Explicit internal link destinations across support matrix operations (#19)."""

import pikepdf
import pytest
from pikepdf import Array, Dictionary, Name, String

from iceshelf_capture.batch_compose import create_batch_plan, parse_layout
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.execution import apply_plan
from iceshelf_capture.models_features import FeatureReportV5
from iceshelf_capture.planning import create_plan
from tests.support_matrix_helpers import (
    Occurrence,
    assert_outputs,
    assert_pages,
    identity_pdf,
    page_facts,
    prepare,
    removed,
    with_annotation,
)


def links(pdf, to_first=False):
    """Links between pages 2 and 3; ``to_first`` adds one from page 2 to page 1."""
    wanted = [(2, 3, "dest"), (2, 3, "goto"), (3, 2, "back")]
    for page, target, style in [*wanted, *([(2, 1, "first")] if to_first else [])]:
        annot = Dictionary(
            Type=Name.Annot, Subtype=Name.Link, Rect=Array([10, 20, 30, 40]), Contents=String(style)
        )
        dest = Array([pdf.pages[target - 1].obj, Name.Fit])
        if style == "goto":
            annot.A = Dictionary(S=Name.GoTo, D=dest)
        else:
            annot.Dest = dest
        with_annotation(pdf, page, annot)


def check_link(pdf, annot, target_index, path, source, source_page):
    assert annot.Subtype == Name.Link
    assert list(annot.Rect) == [10, 20, 30, 40]
    style = str(annot.Contents)
    dest = annot.A.D if style == "goto" else annot.Dest
    if style == "goto":
        assert annot.A.S == Name.GoTo
    assert dest[1] == Name.Fit
    indices = [i for i, page in enumerate(pdf.pages) if page.obj.objgen == dest[0].objgen]
    assert indices == [target_index]
    assert page_facts(path, indices[0]) == page_facts(source, source_page - 1)


@pytest.mark.parametrize("name", ["rotate", "reorder", "copy", "split"])
def test_internal_links_remapped_within_output(tmp_path, name):
    # The copied page is page 1: a link to it has to target its first occurrence.
    copied = name == "copy"
    source = identity_pdf(tmp_path / "source.pdf", change=lambda pdf: links(pdf, to_first=copied))
    before = source.read_bytes()
    prepared = prepare(name, [source])
    output = tmp_path / "run"
    prepared.apply(output)
    assert_outputs(prepared, [source], output)
    assert removed(output) == set()
    for filename, occurrences in zip(prepared.files, prepared.pages, strict=True):
        path = output / filename
        with pikepdf.open(path) as pdf:
            for page, occurrence in zip(pdf.pages, occurrences, strict=True):
                annots = page.obj.get("/Annots", [])
                on_second = ["dest", "goto", *(["first"] if copied else [])]
                expected = {1: [], 2: on_second, 3: ["back"]}[occurrence.page]
                assert [str(a.Contents) for a in annots] == expected
                for annot in annots:
                    target = {"back": 2, "first": 1}.get(str(annot.Contents), 3)
                    target_index = next(
                        i for i, occ in enumerate(occurrences) if occ.page == target
                    )
                    check_link(pdf, annot, target_index, path, source, target)
    assert source.read_bytes() == before


@pytest.mark.parametrize("name", ["exclude", "split"])
def test_dead_links_removed_and_recorded(tmp_path, name):
    def with_survivor(pdf):
        links(pdf)
        with_annotation(
            pdf,
            2,
            Dictionary(
                Type=Name.Annot,
                Subtype=Name.Text,
                Rect=Array([10, 20, 30, 40]),
                Contents=String("survivor"),
            ),
        )

    source = identity_pdf(tmp_path / "source.pdf", change=with_survivor)
    before = source.read_bytes()
    output = tmp_path / "run"
    if name == "exclude":
        plan = create_plan(source, order=(1, 2), exclusions=((3, "excluded"),))
        apply_plan(plan, source, output)
        filenames = ("result.pdf",)
        pages = ((Occurrence(0, 1), Occurrence(0, 2)),)
    else:
        layout = parse_layout(
            b'{"schema_version":"layout/1","outputs":[{"pages":["1:1","1:2"]},{"pages":["1:3"]}]}'
        )
        plan = create_batch_plan([source], layout)
        apply_batch_plan(plan, [source], output)
        filenames = tuple(item.file_name for item in plan.outputs)
        pages = ((Occurrence(0, 1), Occurrence(0, 2)), (Occurrence(0, 3),))
    assert (output / "COMPLETE").exists()
    for filename, occurrences in zip(filenames, pages, strict=True):
        assert_pages(output / filename, occurrences, [source])
        with pikepdf.open(output / filename) as pdf:
            for page, occurrence in zip(pdf.pages, occurrences, strict=True):
                annots = page.obj.get("/Annots", [])
                assert len(annots) == (1 if occurrence.page == 2 else 0)
                if annots:
                    assert annots[0].Subtype == Name.Text
                    assert str(annots[0].Contents) == "survivor"
                    assert list(annots[0].Rect) == [10, 20, 30, 40]
    expected = {("dead_links", 0, filename) for filename in filenames}
    assert removed(output) == expected
    report = FeatureReportV5.model_validate_json((output / "features.json").read_bytes())
    assert {(r.output_file, r.output_pages) for r in report.removed} == (
        {(filenames[0], (2,))}
        if name == "exclude"
        else {(filenames[0], (2,)), (filenames[1], (1,))}
    )
    assert source.read_bytes() == before
