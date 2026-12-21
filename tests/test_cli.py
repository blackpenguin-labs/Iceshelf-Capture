import json
import re

import pytest
from typer.testing import CliRunner

from iceshelf_capture.cli import app

runner = CliRunner()
LIMITS_ONLY_WARNING = "Warning: limits-only isolation is for trusted local input only."

CONTENT = "SYNTHETIC-CONTENT-MARKER"
TAG = "SYNTHETIC-TAG-MARKER"
KEY = "SYNTHETIC-KEY-MARKER"
DIRECTORY = "SYNTHETIC-PATH-MARKER"
PAGE_ID = "sha256:" + "0" * 64 + ":page:1"


def test_cli_full_slice(source, tmp_path):
    inspection = runner.invoke(app, ["inspect", str(source), "--json"])
    assert inspection.exit_code == 0, inspection.output
    assert json.loads(inspection.stdout)["source"]["page_count"] == 3
    assert "Error:" not in inspection.stderr
    plan = tmp_path / "plan.json"
    planned = runner.invoke(
        app, ["plan", "create", str(source), "--rotate", "2:90", "--output", str(plan)]
    )
    assert planned.exit_code == 0, planned.output
    assert json.loads(planned.stdout)["plan_digest"]
    output = tmp_path / "out"
    applied = runner.invoke(
        app, ["apply", str(plan), "--input", str(source), "--output-dir", str(output)]
    )
    assert applied.exit_code == 0, applied.output
    assert json.loads(applied.stdout)["complete"] is True
    assert "Error:" not in applied.stderr
    assert (output / "COMPLETE").is_file()


def test_cli_errors_use_stderr_and_nonzero_exit(source, tmp_path):
    result = runner.invoke(
        app, ["plan", "create", str(source), "--rotate", "bad", "--output", str(tmp_path / "p")]
    )
    assert result.exit_code == 1
    assert result.stdout == ""
    assert "PAGE:DEGREES" in result.stderr
    assert not (tmp_path / "p").exists()


def test_cli_invalid_plan_is_reported_without_traceback(source, tmp_path):
    plan = tmp_path / "bad.json"
    plan.write_text("{}")
    result = runner.invoke(
        app, ["apply", str(plan), "--input", str(source), "--output-dir", str(tmp_path / "out")]
    )
    assert result.exit_code == 1
    assert result.stdout == ""
    assert "Error:" in result.stderr
    assert not (tmp_path / "out").exists()


def assert_rejected(result, out, *markers):
    """Rejected input: exit 1, empty stdout, no artifacts, and no echoed value or path."""
    assert result.exit_code == 1, result.output
    assert result.stdout == ""
    for marker in markers:
        assert marker not in result.stderr
    # The limits-only mode warning may precede the single error line.
    lines = [line for line in result.stderr.splitlines() if line != LIMITS_ONLY_WARNING]
    assert len(lines) == 1 and lines[0].startswith("Error: "), result.stderr
    assert len(result.stderr) < 1000
    assert not out.exists()


def apply_plan_text(tmp_path, text):
    plan = tmp_path / "plan.json"
    plan.write_text(text)
    out = tmp_path / "out"
    result = runner.invoke(
        app,
        ["apply", str(plan), "--input", str(tmp_path / "unused.pdf"), "--output-dir", str(out)],
    )
    return result, out


def test_cli_apply_overlong_reason_does_not_echo_the_value(tmp_path):
    plan = {
        "schema_version": "plan/2",
        "exclusions": [{"source_page_id": PAGE_ID, "reason": (CONTENT + " ") * 30}],
    }
    result, out = apply_plan_text(tmp_path, json.dumps(plan))
    assert_rejected(result, out, CONTENT, "input_value", "[type=")
    assert "plan/2.exclusions.0.reason: string_too_long" in result.stderr


@pytest.mark.parametrize(
    "plan",
    [
        {"schema_version": f"plan/{TAG}"},
        {"schema_version": TAG},
        {"schema_version": "plan/2", KEY: CONTENT},
        {"schema_version": "plan/2", "exclusions": {KEY: CONTENT}},
        {"schema_version": "plan/2", "exclusions": [{"source_page_id": PAGE_ID, KEY: 1}]},
        {"schema_version": "plan/2", "operations": [{"op": TAG}], "exclusions": CONTENT},
    ],
)
def test_cli_apply_attacker_controlled_tags_and_keys_are_replaced(tmp_path, plan):
    result, out = apply_plan_text(tmp_path, json.dumps(plan))
    assert_rejected(result, out, CONTENT, TAG, KEY)


@pytest.mark.parametrize(
    ("plan", "shown"),
    [
        # An extra key named like a field of some other model is still just a submitted key.
        ({"schema_version": "plan/2", "text": 0}, "plan/2.<value>: extra_forbidden"),
        ({"schema_version": "plan/2", "devices": 0}, "plan/2.<value>: extra_forbidden"),
        (
            {"schema_version": "plan/2", "exclusions": [{"source_page_id": PAGE_ID, "pin": 1}]},
            "plan/2.exclusions.0.<value>: extra_forbidden",
        ),
        # A declared field keeps its name; the fixed vocabulary stays useful.
        (
            {"schema_version": "plan/2", "exclusions": [{"source_page_id": 1, "reason": "x"}]},
            "plan/2.exclusions.0.source_page_id:",
        ),
    ],
)
def test_cli_apply_locations_are_resolved_against_the_input_model(tmp_path, plan, shown):
    result, out = apply_plan_text(tmp_path, json.dumps(plan))
    assert_rejected(result, out)
    assert shown in result.stderr
    assert "plan/2.text" not in result.stderr
    assert "plan/2.devices" not in result.stderr
    assert ".pin" not in result.stderr


def test_cli_apply_unknown_tag_lists_only_the_schemas_own_tags(tmp_path):
    result, out = apply_plan_text(tmp_path, json.dumps({"schema_version": f"plan/{TAG}"}))
    assert_rejected(result, out, TAG)
    assert (
        "union_tag_invalid (expected plan/1, plan/2, plan/3, plan/4, plan/5, plan/6)"
        in result.stderr
    )


def test_cli_apply_malformed_json_does_not_echo_the_value(tmp_path):
    result, out = apply_plan_text(tmp_path, '{"reason": "' + CONTENT + '"')
    assert_rejected(result, out, CONTENT)


def test_cli_missing_files_do_not_reveal_caller_paths(source, tmp_path):
    hidden = tmp_path / DIRECTORY
    out = tmp_path / "out"
    missing_plan = runner.invoke(
        app, ["apply", str(hidden / "plan.json"), "--input", str(source), "--output-dir", str(out)]
    )
    assert_rejected(missing_plan, out, DIRECTORY, str(tmp_path), "plan.json")
    plan = tmp_path / "plan.json"
    created = runner.invoke(
        app, ["plan", "create", str(source), "--rotate", "2:90", "--output", str(plan)]
    )
    assert created.exit_code == 0, created.output
    missing_input = runner.invoke(
        app, ["apply", str(plan), "--input", str(hidden / "in.pdf"), "--output-dir", str(out)]
    )
    assert_rejected(missing_input, out, DIRECTORY, str(tmp_path), "in.pdf")
    missing_source = runner.invoke(app, ["inspect", str(hidden / "in.pdf")])
    assert_rejected(missing_source, out, DIRECTORY, str(tmp_path), "in.pdf")


def test_cli_usage_errors_keep_fixed_option_names(tmp_path):
    result = runner.invoke(app, ["apply", str(tmp_path / "plan.json")])
    assert result.exit_code == 2
    # Typer forces Rich terminal styling under GITHUB_ACTIONS, FORCE_COLOR or PY_COLORS.
    assert "--input" in re.sub(r"\x1b\[[0-9;]*m", "", result.stderr)
