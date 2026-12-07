"""The CLI error-code check that a fresh installation runs outside the source tree (#187)."""

import json
from subprocess import CompletedProcess

import pytest

from examples import error_report_smoke
from iceshelf_capture import limits


def run(source, workdir, capsys):
    workdir.mkdir()
    status = error_report_smoke.main(
        [str(source), str(workdir), "--isolation", limits.DEFAULT_MODE]
    )
    output = capsys.readouterr().out
    assert len(output.splitlines()) == 1
    return status, json.loads(output)


def test_every_documented_failure_reports_its_code_through_the_cli(source, tmp_path, capsys):
    original = source.read_bytes()
    status, report = run(source, tmp_path / "work", capsys)
    assert status == 0, report
    assert report["ok"] is True
    assert report["cases"] == {
        "changed_source": "PLAN_STALE:correct",
        "edited_plan": "PLAN_INVALID:correct",
        "second_apply": "OUTPUT_EXISTS:recover",
        "resume_of_complete_run": "RUN_COMPLETE:recover",
        "missing_source": "IO_ERROR:operator",
    }
    assert source.read_bytes() == original


def test_an_unexpected_code_fails_the_check_and_is_shown(source, tmp_path, capsys, monkeypatch):
    """Negative control: the check compares against the contract, it does not echo the CLI."""
    monkeypatch.setitem(error_report_smoke.EXPECTED, "second_apply", ("RUN_COMPLETE", "recover"))
    status, report = run(source, tmp_path / "work", capsys)
    assert status == 1 and report["ok"] is False
    assert report["cases"]["second_apply"] == "OUTPUT_EXISTS:recover"


REPORT = {
    "schema_version": "error/1",
    "code": "PLAN_STALE",
    "action": "correct",
    "message": "Input differs from the plan's source snapshot.",
    "context": {},
}


def check(stderr, *, code=1, stdout="", private="/work"):
    return error_report_smoke.observed(CompletedProcess([], code, stdout, stderr), private)


def test_a_complete_report_after_a_warning_is_accepted():
    line = json.dumps(REPORT)
    assert check(line + "\n") == "PLAN_STALE:correct"
    assert check("Warning: limits-only isolation.\n" + line) == "PLAN_STALE:correct"


@pytest.mark.parametrize(
    "stderr,code,stdout,reason",
    [
        (json.dumps(REPORT), 0, "", "exit code 0"),
        (json.dumps(REPORT), 1, "artifact", "output on stdout"),
        ("", 1, "", "no JSON report on stderr"),
        ("Error: text\n", 1, "", "no JSON report on stderr"),
        ("Error: text\n" + json.dumps(REPORT), 1, "", "other text on stderr"),
        ("/work/job\n" + json.dumps(REPORT), 1, "", "other text on stderr"),
        (
            json.dumps({**REPORT, "message": "in /work/job"}),
            1,
            "",
            "work directory path in the report",
        ),
        (
            json.dumps({k: v for k, v in REPORT.items() if k != "message"}),
            1,
            "",
            "not an error/1 report",
        ),
        (json.dumps({**REPORT, "message": ""}), 1, "", "not an error/1 report"),
        (json.dumps({**REPORT, "message": "m" * 2001}), 1, "", "not an error/1 report"),
        (
            json.dumps({**REPORT, "message": "1\u2013128"}, ensure_ascii=False),
            1,
            "",
            "report is not ASCII",
        ),
        (json.dumps({**REPORT, "extra": 1}), 1, "", "not an error/1 report"),
        (json.dumps({**REPORT, "action": "retry"}), 1, "", "not an error/1 report"),
        (json.dumps({**REPORT, "schema_version": "error/2"}), 1, "", "not an error/1 report"),
        (json.dumps({**REPORT, "context": []}), 1, "", "not an error/1 report"),
        (json.dumps([REPORT]), 1, "", "not an error/1 report"),
    ],
)
def test_an_incomplete_or_misplaced_report_is_refused(stderr, code, stdout, reason):
    assert check(stderr, code=code, stdout=stdout) == reason
