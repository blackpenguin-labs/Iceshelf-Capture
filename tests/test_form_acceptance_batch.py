"""AcroForm composition through real plan/3 Apply: split, merge, and copies."""

import io
import json

import pikepdf
import pytest
from pikepdf import Name

from iceshelf_capture.batch_compose import create_batch_plan, parse_layout
from iceshelf_capture.batch_execution import apply_batch_plan
from tests.deskew_fixtures import center_block, tiny_page
from tests.form_acceptance_helpers import GOTO_GONE, GOTO_KEPT, acceptance_form
from tests.form_output_checks import assert_field_keys, audit, field_names, removed, widget
from tests.form_pdfium import read_form, render_page


def apply_layout(sources, outputs, directory):
    layout = parse_layout(
        json.dumps(
            {"schema_version": "layout/1", "outputs": [{"pages": o} for o in outputs]}
        ).encode()
    )
    apply_batch_plan(create_batch_plan(sources, layout), sources, directory)
    return [directory / f"result-{n}.pdf" for n in range(1, len(outputs) + 1)]


@pytest.fixture
def source(tmp_path):
    return acceptance_form(tmp_path / "form.pdf")


def test_split_keeps_fields_and_retargets_goto_per_output(source, tmp_path):
    first, second, third = apply_layout(
        [source], [["1:1"], ["1:2", "1:3"], ["1:4", "1:5"]], tmp_path / "out"
    )
    before = read_form(source)
    assert read_form(first) == [before[0]]
    assert read_form(second) == [before[1], before[2]]
    assert read_form(third) == [before[3], before[4]]
    for path in (first, second, third):
        audit(path)
        with pikepdf.open(path) as pdf:
            assert_field_keys(pdf)
    # Twin has a widget on pages 1 and 4: each output keeps its own, with the same value.
    with pikepdf.open(first) as one, pikepdf.open(third) as three:
        assert (
            len(widget(one, 1, "Twin").Parent.Kids)
            == len(widget(three, 1, "Twin").Parent.Kids)
            == 1
        )
    with pikepdf.open(second) as pdf:
        kept = widget(pdf, 1, GOTO_KEPT)
        assert kept.A.D[0].objgen == pdf.pages[1].obj.objgen  # source page 3
        assert "/A" not in widget(pdf, 1, GOTO_GONE)
        assert "Last" not in field_names(pdf)
    # Every output loses the /CO calculation order; pages 1 and 4 also lose Ghost or Last.
    assert removed(tmp_path / "out") == {
        (feature, 0, f"result-{n}.pdf")
        for feature in ("form_actions", "form_fields")
        for n in (1, 2, 3)
    }
    assert render_page(first, 0).tobytes() == render_page(source, 0).tobytes()


def test_merge_of_two_different_forms(source, tmp_path):
    other = acceptance_form(tmp_path / "other.pdf", tag="b_")
    pages = ["2:1", "1:1", "1:2", "2:2", "1:3", "2:3", "2:4", "1:4", "2:5", "1:5"]
    (merged,) = apply_layout([source, other], [pages], tmp_path / "out")
    sources = [read_form(source), read_form(other)]
    after = read_form(merged)
    for number, page in enumerate(pages):
        i, n = (int(part) for part in page.split(":"))
        assert after[number] == sources[i - 1][n - 1]
    audit(merged)
    with pikepdf.open(merged) as pdf:
        assert_field_keys(pdf)
        assert_field_keys(pdf, "b_")
        names = field_names(pdf)
        assert len(names) == len(set(names)) and "b_Name" in names and "Name" in names
        assert len(pdf.Root.AcroForm.Fields) == 2 * 12  # roots of both forms, Ghost excluded
        assert list(pdf.Root.AcroForm.DR.Font.keys()) == ["/Helv"]
    assert {r for r in removed(tmp_path / "out") if r[0] == "form_actions"} == {
        ("form_actions", 0, "result-1.pdf"),
        ("form_actions", 1, "result-1.pdf"),
    }


def test_copy_of_a_page_without_widgets(source, tmp_path):
    pages = ["1:1", "1:2", "1:3", "1:4", "1:5", "1:5+copy"]
    (copied,) = apply_layout([source], [pages], tmp_path / "out")
    before, after = read_form(source), read_form(copied)
    assert after == [*before, before[4]] and after[4] == after[5] == []
    audit(copied)
    with pikepdf.open(copied) as pdf:
        assert len(pdf.pages) == 6 and Name.AcroForm in pdf.Root


def test_deskew_of_a_page_without_widgets_keeps_the_form(source, tmp_path):
    scanned = tmp_path / "scanned.pdf"
    with (
        pikepdf.open(source) as pdf,
        pikepdf.open(io.BytesIO(tiny_page(lambda image: center_block(image, size=20)))) as scan,
    ):
        page = pdf.pages[4]
        page.Resources = pdf.copy_foreign(scan.make_indirect(scan.pages[0].Resources))
        page.Contents = pdf.copy_foreign(scan.pages[0].Contents)
        pdf.save(scanned)
    layout = parse_layout(
        json.dumps(
            {
                "schema_version": "layout/2",
                "outputs": [{"pages": ["1:1", "1:2", "1:3", "1:4", "1:5~1.00"]}],
            }
        ).encode()
    )
    manifest = apply_batch_plan(create_batch_plan([scanned], layout), [scanned], tmp_path / "out")
    assert manifest.outputs[0].pages[4].deskew is not None
    result = tmp_path / "out" / "result-1.pdf"
    assert read_form(result)[:4] == read_form(source)[:4]
    audit(result)
