"""A4 scanner borders need more than the historical 2 percent fit at 2.2 degrees."""

import json

import pytest
from PIL import ImageDraw
from test_deskew_render_drift import BOUNDS, INK, PAPER, page_bytes, stroke_scan
from test_status import _resign_manifest
from typer.testing import CliRunner

from iceshelf_capture import deskew
from iceshelf_capture.batch_compose import create_batch_plan
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.cli import app
from iceshelf_capture.errors import DeskewRejectedError
from iceshelf_capture.models_batch import LayoutOutputV2, LayoutV2, ManifestV6, PlanV6
from iceshelf_capture.plan_io import parse_plan
from iceshelf_capture.status import run_status


@pytest.fixture(scope="module")
def scan(tmp_path_factory):
    image = stroke_scan().rotate(2.2, fillcolor=PAPER)
    ImageDraw.Draw(image).rectangle((0, 0, image.width - 1, image.height - 1), outline=INK, width=8)
    path = tmp_path_factory.mktemp("border") / "scan.pdf"
    path.write_bytes(page_bytes(image))
    return path


def layout(*pages):
    return LayoutV2(schema_version="layout/2", outputs=(LayoutOutputV2(pages=pages),))


def test_default_deskews_all_four_edges_and_verifies_the_bound_scale(scan, tmp_path):
    plan = create_batch_plan([scan], layout("1:1~2.2", "1:1+copy"))
    assert isinstance(plan, PlanV6)
    fitted, plain = plan.outputs[0].pages
    assert 0.95 <= fitted.deskew_scale < 0.98
    assert plain.deskew_scale == 1
    assert parse_plan(plan.model_dump_json().encode()) == plan
    out = tmp_path / "out"
    manifest = apply_batch_plan(plan, [scan], out)
    assert isinstance(manifest, ManifestV6)
    first, second = manifest.outputs[0].pages
    assert first.deskew.scale == fitted.deskew_scale
    assert first.deskew.matrix == deskew.deskew_matrix(2.2, BOUNDS, fitted.deskew_scale)
    assert second.deskew is None
    assert run_status(out).state == "complete"

    # Even a valid smaller scale with updated receipt hashes must match the plan.
    changed = manifest.model_dump(mode="json")
    changed["outputs"][0]["pages"][0]["deskew"]["scale"] = 0.90
    _resign_manifest(out, changed)
    assert run_status(out).reason == "complete_invalid"


@pytest.mark.parametrize(("degrees", "options"), [(2.2, {"min_fit_scale": 0.98}), (3.0, {})])
def test_truncation_reports_the_overshoot_at_the_floor(scan, degrees, options):
    with pytest.raises(DeskewRejectedError) as caught:
        create_batch_plan([scan], layout(f"1:1~{degrees}"), **options)
    assert [r.reason for r in caught.value.rejected] == ["truncation"]
    floor = options.get("min_fit_scale", 0.95)
    matrix = deskew.deskew_matrix(degrees, BOUNDS, floor)
    # First pixel of the last row, at 150 DPI, is the limiting foreground point.
    margin = round(deskew.margin_pt(matrix, BOUNDS, (0.0, 72 / 150)), 3)
    assert f"scaling it to {floor} would move ink {-margin:.2f} pt outside" in str(caught.value)


def test_cli_floor_allows_a_smaller_scale_and_apply_uses_it(scan, tmp_path):
    layout_path = tmp_path / "layout.json"
    layout_path.write_text(layout("1:1~3").model_dump_json())
    path = tmp_path / "plan.json"
    runner = CliRunner()
    args = [
        "plan",
        "compose",
        "--input",
        str(scan),
        "--layout",
        str(layout_path),
        "--output",
        str(path),
        "--min-fit-scale",
    ]
    for floor in ("1", "0.90001"):
        rejected = runner.invoke(app, [*args, floor])
        assert rejected.exit_code == 1 and not path.exists()
        assert (
            "rotating by 3 degrees would move ink" if floor == "1" else "min_fit_scale"
        ) in rejected.stderr
    result = runner.invoke(app, [*args, "0.90"])
    assert result.exit_code == 0, result.output
    scale = parse_plan(path.read_bytes()).outputs[0].pages[0].deskew_scale
    assert 0.90 <= scale < 0.95
    out = tmp_path / "out"
    applied = runner.invoke(
        app, ["apply", str(path), "--input", str(scan), "--output-dir", str(out)]
    )
    assert applied.exit_code == 0, applied.output
    assert json.loads((out / "manifest.json").read_bytes())["schema_version"] == "manifest/6"
    assert run_status(out).state == "complete"
