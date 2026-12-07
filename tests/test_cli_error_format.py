"""``iceshelf-capture --error-format json``: one error/1 line on stderr (#187).

Everything else stays unchanged.
"""

import json
import subprocess
import sys
from pathlib import Path

import pikepdf
import pytest
from batch_helpers import make_input
from typer.testing import CliRunner

from iceshelf_capture import cli
from iceshelf_capture.cli import app
from iceshelf_capture.diagnostics import ErrorReport

runner = CliRunner()
PROFILE = Path(__file__).resolve().parents[1] / "corpus" / "profiles" / "testpack-form.json"
JSON = ["--error-format", "json"]
SECRET = "SYNTHETIC-PRIVATE-MARKER"
WARNING = "Warning: limits-only isolation is for trusted local input only."


def diagnostics(result) -> list[str]:
    """Stderr lines without the warning of the limits-only mode that local test runs use."""
    return [line for line in result.stderr.splitlines() if line != WARNING]


def report_of(result) -> ErrorReport:
    """The report of a failed command: its last stderr line, strictly validated."""
    assert result.exit_code == 1, result.output
    assert result.stdout == ""
    line = result.stderr.splitlines()[-1]
    assert line.isascii() and "Error:" not in result.stderr
    return ErrorReport.model_validate_json(line)


@pytest.fixture
def job(source, tmp_path):
    """A source in a directory with a private name, and a stored plan for it."""
    private = tmp_path / SECRET
    private.mkdir()
    pdf = source.rename(private / f"{SECRET}.pdf")
    plan = private / "plan.json"
    created = runner.invoke(
        app, ["plan", "create", str(pdf), "--rotate", "2:90", "--output", str(plan)]
    )
    assert created.exit_code == 0, created.output
    return pdf, plan, private / "out"


def apply(pdf, plan, out, *options):
    return ["apply", str(plan), "--input", str(pdf), "--output-dir", str(out), *options]


def stale(job):
    pdf, plan, out = job
    make_input(pdf.with_name("new.pdf"), "CHANGED", count=3).replace(pdf)
    return apply(pdf, plan, out)


def edited(job):
    pdf, plan, out = job
    data = json.loads(plan.read_bytes())
    data["operations"][0]["delta_clockwise"] = 180
    plan.write_text(json.dumps(data))
    return apply(pdf, plan, out)


def malformed(job):
    pdf, plan, out = job
    plan.write_text(json.dumps({"schema_version": "plan/1", SECRET: SECRET}))
    return apply(pdf, plan, out)


def applied_twice(job):
    assert runner.invoke(app, apply(*job)).exit_code == 0
    return apply(*job)


def resumed_when_complete(job):
    assert runner.invoke(app, apply(*job)).exit_code == 0
    return apply(*job, "--resume")


def missing_source(job):
    pdf, plan, out = job
    return apply(pdf.with_name(f"missing-{SECRET}.pdf"), plan, out)


def encrypted(job):
    pdf, _, _ = job
    with pikepdf.open(pdf, allow_overwriting_input=True) as document:
        document.save(pdf, encryption=pikepdf.Encryption(owner="owner", user="user"))
    return ["inspect", str(pdf), "--json"]


def bad_option(job):
    pdf, plan, _ = job
    return ["plan", "create", str(pdf), "--rotate", SECRET, "--output", str(plan.with_name("p2"))]


def secret_exclusion(job):
    pdf, plan, _ = job
    target = str(plan.with_name("p3"))
    return ["plan", "create", str(pdf), "--exclude", f"9:{SECRET}", "--output", target]


CASES = [
    (stale, "PLAN_STALE", "correct"),
    (edited, "PLAN_INVALID", "correct"),
    (malformed, "PLAN_INVALID", "correct"),
    (applied_twice, "OUTPUT_EXISTS", "recover"),
    (resumed_when_complete, "RUN_COMPLETE", "recover"),
    (missing_source, "IO_ERROR", "operator"),
    (encrypted, "INPUT_REJECTED", "correct"),
    (bad_option, "REJECTED", "correct"),
    (secret_exclusion, "REJECTED", "correct"),
]


@pytest.mark.parametrize("arrange,code,action", CASES, ids=[case[0].__name__ for case in CASES])
def test_a_failure_is_one_report_without_private_text(job, arrange, code, action):
    arguments = arrange(job)
    result = runner.invoke(app, [*JSON, *arguments])
    report = report_of(result)
    assert (report.code, report.action) == (code, action)
    assert SECRET not in result.stderr
    assert len(diagnostics(result)) == 1


@pytest.mark.parametrize("arrange,code,action", CASES, ids=[case[0].__name__ for case in CASES])
def test_the_default_format_is_the_unchanged_error_line(job, arrange, code, action):
    """Same cases without the option: text on stderr, exit 1, nothing on stdout, no JSON."""
    result = runner.invoke(app, arrange(job))
    assert result.exit_code == 1
    assert result.stdout == ""
    (line,) = diagnostics(result)
    assert line.startswith("Error: ")
    assert "schema_version" not in result.stderr and SECRET not in result.stderr


def test_the_schema_failure_of_a_plan_keeps_its_text_and_lists_safe_issues(job):
    arguments = malformed(job)
    text = runner.invoke(app, arguments)
    report = report_of(runner.invoke(app, [*JSON, *arguments]))
    assert diagnostics(text) == [f"Error: {report.message}"]
    assert report.message.startswith("Invalid input (")
    assert report.context["total"] >= 1 and report.context["issues"]
    assert SECRET not in json.dumps(report.context)


def test_text_layer_commands_use_the_plan_and_run_codes(job, tmp_path):
    """An oversized or malformed text-layer plan is PLAN_INVALID, a damaged source run
    RUN_BLOCKED: the same codes as for the organizing commands."""
    pdf, plan, out = job
    assert runner.invoke(app, apply(pdf, plan, out)).exit_code == 0
    absent = str(tmp_path / "absent.json")
    layer = ["textlayer", "apply", "PLAN", "--run", str(out), "--observations", absent]
    layer += ["--output-dir", str(tmp_path / "layer")]
    big = tmp_path / "big.json"
    big.write_bytes(b" " * (8 * 1024 * 1024 + 1))
    malformed = tmp_path / "malformed.json"
    malformed.write_text(json.dumps({"schema_version": "textlayer-plan/3", SECRET: SECRET}))
    for plan_file in (big, malformed):
        layer[2] = str(plan_file)
        result = runner.invoke(app, [*JSON, *layer])
        assert report_of(result).code == "PLAN_INVALID", plan_file.name
        assert SECRET not in result.stderr and not (tmp_path / "layer").exists()

    (out / "foreign.txt").write_text("not an artifact")
    arguments = ["textlayer", "plan", str(out), "--observations", absent]
    arguments += ["--profile", str(PROFILE), "--output", str(tmp_path / "layer.json")]
    report = report_of(runner.invoke(app, [*JSON, *arguments]))
    assert (report.code, report.action) == ("RUN_BLOCKED", "operator")


def test_success_is_identical_with_and_without_the_option(job):
    pdf, plan, out = job
    plain = runner.invoke(app, ["inspect", str(pdf), "--json"])
    chosen = runner.invoke(app, [*JSON, "inspect", str(pdf), "--json"])
    assert plain.exit_code == chosen.exit_code == 0
    assert plain.stdout == chosen.stdout and diagnostics(chosen) == []
    applied = runner.invoke(app, [*JSON, *apply(pdf, plan, out)])
    assert applied.exit_code == 0 and diagnostics(applied) == []
    assert json.loads(applied.stdout)["complete"] is True
    status = runner.invoke(app, [*JSON, "status", str(out), "--json"])
    assert status.exit_code == 0 and json.loads(status.stdout)["state"] == "complete"


def test_a_blocked_run_keeps_its_status_exit_code_and_artifact(job):
    """status reports on stdout with its own exit codes; that is not an error report."""
    pdf, plan, out = job
    assert runner.invoke(app, apply(pdf, plan, out)).exit_code == 0
    (out / "foreign.txt").write_text("not an artifact")
    status = runner.invoke(app, [*JSON, "status", str(out), "--json"])
    assert status.exit_code == 4 and diagnostics(status) == []
    assert json.loads(status.stdout)["state"] == "blocked"


def test_the_report_is_the_last_line_after_a_warning(job):
    pdf, plan, out = job
    arguments = [*JSON, *stale((pdf, plan, out)), "--isolation", "limits-only"]
    result = runner.invoke(app, arguments)
    lines = result.stderr.splitlines()
    assert lines[0] == WARNING
    assert report_of(result).code == "PLAN_STALE" and len(lines) == 2


def test_an_unexpected_error_is_internal_without_its_text(job, monkeypatch):
    pdf, _, _ = job

    def broken(*args, **kwargs):
        raise RuntimeError(f"{SECRET} from a dependency")

    monkeypatch.setattr(cli, "inspect_pdf", broken)
    result = runner.invoke(app, [*JSON, "inspect", str(pdf)])
    report = report_of(result)
    assert (report.code, report.action, report.context) == (
        "INTERNAL",
        "operator",
        {"type": "RuntimeError"},
    )
    assert SECRET not in result.stderr
    # The text format is unchanged: the exception propagates with its traceback.
    plain = runner.invoke(app, ["inspect", str(pdf)])
    assert isinstance(plain.exception, RuntimeError) and plain.exit_code == 1


def test_an_output_failure_reports_its_check_without_private_text(job, monkeypatch):
    """#207: the check reaches the error/1 line; the text line keeps the fixed message."""
    from iceshelf_capture.errors import output_invalid

    pdf, _, _ = job

    def rejected(*args, **kwargs):
        raise output_invalid("page_links")

    monkeypatch.setattr(cli, "inspect_pdf", rejected)
    result = runner.invoke(app, [*JSON, "inspect", str(pdf)])
    report = report_of(result)
    assert (report.code, report.action, report.context) == (
        "OUTPUT_INVALID",
        "operator",
        {"check": "page_links"},
    )
    assert SECRET not in result.stderr
    plain = runner.invoke(app, ["inspect", str(pdf)])
    assert diagnostics(plain) == [
        "Error: OUTPUT_INVALID: Output failed structural validation; result is incomplete."
    ]


def test_usage_errors_keep_exit_code_two_and_their_text(job):
    pdf, _, _ = job
    for arguments in ([*JSON, "apply"], ["--error-format", "yaml", "inspect", str(pdf)]):
        result = runner.invoke(app, arguments)
        assert result.exit_code == 2
        assert "schema_version" not in result.output


def test_the_format_does_not_leak_into_the_next_invocation(job):
    arguments = stale(job)
    assert report_of(runner.invoke(app, [*JSON, *arguments])).code == "PLAN_STALE"
    assert diagnostics(runner.invoke(app, arguments))[0].startswith("Error: ")


def test_the_entry_point_writes_the_report_to_the_real_stderr(job):
    """A real process: stdout stays empty and stderr carries exactly the report."""
    arguments = stale(job)
    result = subprocess.run(
        [sys.executable, "-c", "from iceshelf_capture.cli import app; app()", *JSON, *arguments]
        + ["--isolation", "limits-only"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 1 and result.stdout == ""
    report = ErrorReport.model_validate_json(result.stderr.splitlines()[-1])
    assert (report.schema_version, report.code) == ("error/1", "PLAN_STALE")
    assert SECRET not in result.stderr
