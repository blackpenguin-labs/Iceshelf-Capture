"""Optional content under deskew and across merged inputs (#19).

tests/test_optional_content_acceptance.py owns the layers themselves. These cases pin what
the support matrix says about them: a deskew rebuilds the layers like any composition and
records the removed alternate configurations, and inputs whose layers cannot be merged pass
planning and are rejected by Apply.
"""

import io
import json

import pikepdf
import pytest
from pikepdf import Array, Name

from iceshelf_capture.batch_compose import create_batch_plan, parse_layout
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.diagnostics import error_report
from iceshelf_capture.status import run_status
from tests.deskew_fixtures import center_block, tiny_page
from tests.optional_content_helpers import layered_pdf
from tests.support_matrix_helpers import assert_rejected, originals, removed


def layered_scan(path):
    """One hybrid page: a scanned image under the two layers of ``layered_pdf``."""
    layered = layered_pdf(path.with_name("layers.pdf"))
    scan_bytes = tiny_page(lambda image: center_block(image, size=20))
    with pikepdf.open(layered) as pdf, pikepdf.open(io.BytesIO(scan_bytes)) as scan:
        del pdf.pages[1]
        page = pdf.pages[0]
        resources = pdf.copy_foreign(scan.make_indirect(scan.pages[0].Resources))
        page.Resources.XObject = resources.XObject
        page.Contents = Array([pdf.copy_foreign(scan.pages[0].Contents), page.Contents])
        pdf.save(path)
    return path


def test_a_deskew_rebuilds_the_layers_and_records_the_removed_configurations(tmp_path):
    source = layered_scan(tmp_path / "source.pdf")
    before = originals([source])
    with pikepdf.open(source) as pdf:
        assert "/Configs" in pdf.Root.OCProperties
        groups = len(pdf.Root.OCProperties.OCGs)
        hidden = [str(group.Name) for group in pdf.Root.OCProperties.D.OFF]
    layout = parse_layout(b'{"schema_version":"layout/2","outputs":[{"pages":["1:1~1.00"]}]}')
    output = tmp_path / "run"
    manifest = apply_batch_plan(create_batch_plan([source], layout), [source], output)
    assert manifest.outputs[0].pages[0].deskew is not None
    assert run_status(output).state == "complete"
    assert removed(output) == {("optional_content_configs", 0, "result-1.pdf")}
    with pikepdf.open(output / "result-1.pdf") as pdf:
        layers = pdf.Root.OCProperties
        assert "/Configs" not in layers
        assert len(layers.OCGs) == groups
        assert [str(group.Name) for group in layers.D.OFF] == hidden
    assert originals([source]) == before


def other_intent(path):
    return layered_pdf(path, intent="/Design")


def other_list_mode(path):
    fixture = layered_pdf(path.with_name("fixture.pdf"))
    with pikepdf.open(fixture) as pdf:
        pdf.Root.OCProperties.D.ListMode = Name.VisiblePages
        pdf.save(path)
    return path


@pytest.mark.parametrize("schema", ["layout/1", "layout/2"])
@pytest.mark.parametrize(
    ("second", "named"), [(other_intent, "Intent"), (other_list_mode, "ListMode")]
)
def test_layers_that_cannot_be_merged_pass_planning_and_are_rejected_by_apply(
    tmp_path, schema, second, named
):
    sources = [layered_pdf(tmp_path / "first.pdf"), second(tmp_path / "second.pdf")]
    pages = {"schema_version": schema, "outputs": [{"pages": ["1:1", "1:2", "2:1", "2:2"]}]}
    plan = create_batch_plan(sources, parse_layout(json.dumps(pages).encode()))
    output = tmp_path / "run"
    error = assert_rejected(
        lambda: apply_batch_plan(plan, sources, output),
        sources=sources,
        output=output,
        mentions=named,
    )
    assert error_report(error).action == "correct"
