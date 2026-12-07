"""Textlayer CLI diagnostics: rejected values, tags, keys and caller paths are never echoed."""

import json

import pytest
from test_textlayer import layer_profile
from test_textlayer import layer_run as source_layer_run
from typer.testing import CliRunner

from iceshelf_capture.cli import app

pytestmark = pytest.mark.tessdata

layer_run = source_layer_run
runner = CliRunner()
LIMITS_ONLY_WARNING = "Warning: limits-only isolation is for trusted local input only."

CONTENT = "SYNTHETIC-CONTENT-MARKER"
TAG = "SYNTHETIC-TAG-MARKER"
KEY = "SYNTHETIC-KEY-MARKER"
DIRECTORY = "SYNTHETIC-PATH-MARKER"


def assert_rejected(result, out, root, *markers):
    assert result.exit_code == 1, result.output
    assert result.stdout == ""
    for marker in (*markers, DIRECTORY, str(root)):
        assert marker not in result.stderr
    # The limits-only mode warning may precede the single error line.
    lines = [line for line in result.stderr.splitlines() if line != LIMITS_ONLY_WARNING]
    assert len(lines) == 1 and lines[0].startswith("Error: "), result.stderr
    assert len(result.stderr) < 1000
    assert not out.exists()


def edited(path, tmp_path, name, change):
    data = json.loads(path.read_text())
    change(data)
    target = tmp_path / name
    target.write_text(json.dumps(data))
    return target


def plan_args(run, observations, profile, output):
    return [
        "textlayer",
        "plan",
        str(run),
        "--observations",
        str(observations),
        "--profile",
        str(profile),
        "--output",
        str(output),
    ]


def apply_args(plan, run, observations, output_dir):
    return [
        "textlayer",
        "apply",
        str(plan),
        "--run",
        str(run),
        "--observations",
        str(observations),
        "--output-dir",
        str(output_dir),
    ]


@pytest.fixture
def layer_files(layer_run, tmp_path):
    _, _, run, observation, layer, _, _ = layer_run
    profile = tmp_path / "profile.json"
    profile.write_text(layer_profile().model_dump_json())
    plan = tmp_path / "layer-plan.json"
    plan.write_text(json.dumps(layer.model_dump(mode="json")))
    return run, observation, profile, plan


def set_item(path, value):
    def change(data):
        for key in path[:-1]:
            data = data[key]
        data[path[-1]] = value

    return change


def test_textlayer_plan_valid_control(layer_files, tmp_path):
    run, observation, profile, _ = layer_files
    output = tmp_path / "control.json"
    result = runner.invoke(app, plan_args(run, observation, profile, output))
    assert result.exit_code == 0, result.output
    assert output.is_file()
    assert "Error:" not in result.stderr


def test_textlayer_apply_valid_control(layer_files, tmp_path):
    run, observation, _, plan = layer_files
    out = tmp_path / "control-out"
    result = runner.invoke(app, apply_args(plan, run, observation, out))
    assert result.exit_code == 0, result.output
    assert (out / "COMPLETE").is_file()
    assert "Error:" not in result.stderr


@pytest.mark.parametrize(
    "change",
    [
        set_item(["source_sha256"], CONTENT),
        set_item(["observations"], CONTENT),
        set_item([KEY], CONTENT),
        set_item(["schema_version"], f"observation-set/{TAG}"),
    ],
)
def test_textlayer_plan_rejected_observations_are_not_echoed(layer_files, tmp_path, change):
    run, observation, profile, _ = layer_files
    bad = edited(observation, tmp_path, "bad-observations.json", change)
    output = tmp_path / "plan.json"
    result = runner.invoke(app, plan_args(run, bad, profile, output))
    assert_rejected(result, output, tmp_path, CONTENT, TAG, KEY)


def test_textlayer_plan_missing_files_do_not_reveal_paths(layer_files, tmp_path):
    run, observation, profile, _ = layer_files
    hidden = tmp_path / DIRECTORY
    output = tmp_path / "plan.json"
    missing_observation = runner.invoke(
        app, plan_args(run, hidden / "observations.json", profile, output)
    )
    assert_rejected(missing_observation, output, tmp_path, "observations.json")
    missing_run = runner.invoke(app, plan_args(hidden / "run", observation, profile, output))
    assert_rejected(missing_run, output, tmp_path)
    missing_profile = runner.invoke(
        app, plan_args(run, observation, hidden / "profile.json", output)
    )
    assert_rejected(missing_profile, output, tmp_path, "profile.json")


@pytest.mark.parametrize(
    "change",
    [
        set_item(["schema_version"], f"textlayer-plan/{TAG}"),
        set_item(["schema_version"], TAG),
        set_item(["plan_digest"], CONTENT),
        set_item(["outputs", 0, "pages", 0, "decision"], CONTENT),
        set_item(["outputs"], {KEY: CONTENT}),
        set_item([KEY], CONTENT),
    ],
)
def test_textlayer_apply_rejected_plans_are_not_echoed(layer_files, tmp_path, change):
    run, observation, _, plan = layer_files
    bad = edited(plan, tmp_path, "bad-plan.json", change)
    out = tmp_path / "out"
    result = runner.invoke(app, apply_args(bad, run, observation, out))
    assert_rejected(result, out, tmp_path, CONTENT, TAG, KEY)


def test_textlayer_apply_missing_files_do_not_reveal_paths(layer_files, tmp_path):
    run, observation, _, plan = layer_files
    hidden = tmp_path / DIRECTORY
    out = tmp_path / "out"
    missing_plan = runner.invoke(app, apply_args(hidden / "plan.json", run, observation, out))
    assert_rejected(missing_plan, out, tmp_path, "plan.json")
    missing_observation = runner.invoke(
        app, apply_args(plan, run, hidden / "observations.json", out)
    )
    assert_rejected(missing_observation, out, tmp_path, "observations.json")
