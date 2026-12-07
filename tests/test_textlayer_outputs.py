"""Sparse derivative groups and source-run no-overwrite boundary."""

import io

import pikepdf
import pytest
from test_textlayer import independent, layer_profile, layer_run  # noqa: F401

from corpus.testpack import build
from iceshelf_capture.batch_compose import create_batch_plan
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.models_batch import Layout, LayoutOutput
from iceshelf_capture.status import run_status
from iceshelf_capture.textlayer_execution import apply_textlayer_plan
from iceshelf_capture.textlayer_planning import create_textlayer_plan

pytestmark = pytest.mark.tessdata


def test_sparse_outputs_and_no_overwrite(request, tmp_path):
    _, scan, _, observations, _, _, _ = request.getfixturevalue("layer_run")
    native = tmp_path / "native.pdf"
    pack, _ = build()
    with pikepdf.open(io.BytesIO(pack)) as pdf:
        with pikepdf.Pdf.new() as single:
            single.pages.append(pdf.pages[4])
            single.save(native)
    run = tmp_path / "run"
    compose = create_batch_plan(
        [scan, native],
        Layout(
            schema_version="layout/1",
            outputs=(
                LayoutOutput(pages=("1:1",)),
                LayoutOutput(pages=("2:1",)),
                LayoutOutput(pages=("1:1+copy",)),
            ),
        ),
    )
    apply_batch_plan(compose, [scan, native], run)
    before = {p.name: p.read_bytes() for p in run.iterdir() if p.is_file()}
    plan = create_textlayer_plan(run, [observations], profiles=(layer_profile(),))
    assert [o.derivative_file for o in plan.outputs] == [
        "searchable-1.pdf",
        None,
        "searchable-3.pdf",
    ]
    assert plan.outputs[1].pages[0].reason == "no_observation"
    assert plan.outputs[0].pages[0].lines == plan.outputs[2].pages[0].lines
    target = tmp_path / "target"
    apply_textlayer_plan(plan, run, [observations], target)
    assert {p.name for p in target.glob("*.pdf")} == {"searchable-1.pdf", "searchable-3.pdf"}
    assert run_status(target).state == "complete"
    for number in (1, 3):
        assert independent(run / f"result-{number}.pdf", target / f"searchable-{number}.pdf")[0][
            "identical"
        ]
    with pytest.raises(FileExistsError):
        apply_textlayer_plan(plan, run, [observations], run)
    assert before == {p.name: p.read_bytes() for p in run.iterdir() if p.is_file()}
