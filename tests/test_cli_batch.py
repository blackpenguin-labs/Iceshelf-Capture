import json

import pytest
from typer.testing import CliRunner

from iceshelf_capture.cli import app
from iceshelf_capture.models_batch import PlanV3

runner = CliRunner()


def invoke(source, layout, output, *extra):
    return runner.invoke(
        app,
        [
            "plan",
            "compose",
            "--input",
            str(source),
            "--layout",
            str(layout),
            "--output",
            str(output),
            *extra,
        ],
    )


def test_cli_compose_and_no_clobber(source, tmp_path):
    layout = tmp_path / "layout.json"
    layout.write_text(
        json.dumps(
            {
                "schema_version": "layout/1",
                "outputs": [{"pages": ["2:3@90", "1:1", "1:2", "2:1", "2:2", "1:3"]}],
            }
        )
    )
    output = tmp_path / "plan.json"
    result = invoke(source, layout, output, "--input", str(source))
    assert result.exit_code == 0, result.output
    plan = PlanV3.model_validate_json(output.read_bytes())
    assert json.loads(result.stdout) == {
        "plan_file": str(output),
        "plan_digest": plan.plan_digest,
    }
    assert plan.outputs[0].pages[0].source_page_id == "input-2:page:3"
    original = output.read_bytes()
    result = invoke(source, layout, output, "--input", str(source))
    assert result.exit_code == 1
    assert result.stdout == ""
    assert "Error:" in result.stderr
    assert output.read_bytes() == original


@pytest.mark.parametrize(
    "data",
    [
        "{",
        "{}",
        json.dumps(
            {
                "schema_version": "layout/1",
                "outputs": [{"pages": ["1:1"]}],
            }
        ),
    ],
)
def test_cli_compose_errors(source, tmp_path, data):
    layout = tmp_path / "layout.json"
    layout.write_text(data)
    output = tmp_path / "plan.json"
    result = invoke(source, layout, output)
    assert result.exit_code == 1
    assert result.stdout == ""
    assert "Error:" in result.stderr
    assert not output.exists()


def test_cli_missing_layout(source, tmp_path):
    result = invoke(source, tmp_path / "missing", tmp_path / "plan.json")
    assert result.exit_code == 1
    assert "Error:" in result.stderr


def test_cli_explicit_limits_only_warning(source, tmp_path):
    layout = tmp_path / "layout.json"
    layout.write_text(
        json.dumps(
            {
                "schema_version": "layout/1",
                "outputs": [{"pages": ["1:1", "1:2", "1:3"]}],
            }
        )
    )
    result = invoke(source, layout, tmp_path / "plan.json", "--isolation", "limits-only")
    assert result.exit_code == 0, result.output
    assert result.stderr == "Warning: limits-only isolation is for trusted local input only.\n"
