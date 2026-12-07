"""Check the stable error codes of an installed wheel through its CLI (#187).

Usage: python error_report_smoke.py SOURCE.pdf WORKDIR

A program in any language drives ``iceshelf-capture --error-format json`` and reads one ``error/1``
line from stderr when a command fails. This script does that for failures a host must tell apart and
checks each report: exit code 1, nothing on stdout, the expected ``code`` and ``action``, and no
path of the work directory in the report. SOURCE.pdf needs at least two pages and is never modified;
WORKDIR must exist and be empty. It prints one JSON line and exits with 0 only if every case
reported the expected code.
"""

import argparse
import json
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path

# Case name -> (code, action): what docs/consumer-contract.md promises for each failure.
EXPECTED = {
    "changed_source": ("PLAN_STALE", "correct"),
    "edited_plan": ("PLAN_INVALID", "correct"),
    "second_apply": ("OUTPUT_EXISTS", "recover"),
    "resume_of_complete_run": ("RUN_COMPLETE", "recover"),
    "missing_source": ("IO_ERROR", "operator"),
}


def cli(*arguments: object) -> subprocess.CompletedProcess[str]:
    """Run the installed CLI in a fresh interpreter that ignores the current directory."""
    command = [sys.executable, "-I", "-c", "from iceshelf_capture.cli import app; app()"]
    return subprocess.run(
        [*command, *map(str, arguments)], capture_output=True, text=True, timeout=300
    )


FIELDS = {"schema_version", "code", "action", "message", "context"}
MAX_MESSAGE = 2000  # the bound of ErrorReport.message
ACTIONS = {"correct", "recover", "operator"}


def observed(result: subprocess.CompletedProcess[str], private: str) -> str:
    """The ``code:action`` of a failed command, or the reason its report is not acceptable."""
    if result.returncode != 1:
        return f"exit code {result.returncode}"
    if result.stdout:
        return "output on stdout"
    *earlier, last = result.stderr.splitlines() or [""]
    # Only warnings may precede the report; a text error line next to it is a regression.
    if any(not line.startswith("Warning: ") for line in earlier):
        return "other text on stderr"
    if not last.isascii():
        return "report is not ASCII"
    try:
        report = json.loads(last)
    except ValueError:
        return "no JSON report on stderr"
    if not isinstance(report, dict) or set(report) != FIELDS:
        return "not an error/1 report"
    code, action, message = report["code"], report["action"], report["message"]
    if (
        report["schema_version"] != "error/1"
        or not isinstance(code, str)
        or action not in ACTIONS
        or not isinstance(message, str)
        or not 0 < len(message) <= MAX_MESSAGE
        or not isinstance(report["context"], dict)
    ):
        return "not an error/1 report"
    if private in result.stderr:
        return "work directory path in the report"
    return f"{code}:{action}"


def run(source: Path, workdir: Path, *, isolation: str) -> dict:
    if any(workdir.iterdir()):
        raise SystemExit("WORKDIR must be empty.")
    original = source.read_bytes()
    plan, out = workdir / "plan.json", workdir / "run"
    apply = ("--error-format", "json", "apply")
    mode = ("--isolation", isolation)
    created = cli("plan", "create", source, "--rotate", "1:90", "--output", plan, *mode)
    if created.returncode != 0:
        raise SystemExit("The plan could not be created; is SOURCE a PDF?")

    changed = workdir / "changed.pdf"
    changed.write_bytes(original + b"\n% another revision of this file\n")
    edited = workdir / "edited.json"
    data = json.loads(plan.read_bytes())
    data["operations"][0]["delta_clockwise"] = 180
    edited.write_text(json.dumps(data), encoding="utf-8")

    private = str(workdir)
    results = {
        "changed_source": cli(*apply, plan, "--input", changed, "--output-dir", out, *mode),
        "edited_plan": cli(*apply, edited, "--input", source, "--output-dir", out, *mode),
    }
    first = cli(*apply, plan, "--input", source, "--output-dir", out, *mode)
    if first.returncode != 0 or not (out / "COMPLETE").is_file():
        raise SystemExit("The unchanged plan did not complete.")
    results["second_apply"] = cli(*apply, plan, "--input", source, "--output-dir", out, *mode)
    results["resume_of_complete_run"] = cli(
        *apply, plan, "--input", source, "--output-dir", out, "--resume", *mode
    )
    results["missing_source"] = cli(
        *apply, plan, "--input", workdir / "absent.pdf", "--output-dir", workdir / "other", *mode
    )
    cases = {name: observed(result, private) for name, result in results.items()}
    expected = {name: f"{code}:{action}" for name, (code, action) in EXPECTED.items()}
    status = cli("status", out, "--json")
    return {
        "python": ".".join(map(str, sys.version_info[:3])),
        "iceshelf_capture": version("iceshelf-capture"),
        "isolation": isolation,
        "cases": cases,
        "ok": cases == expected
        and status.returncode == 0
        and source.read_bytes() == original
        and not (workdir / "other").exists(),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("source", type=Path, help="PDF with at least two pages; never modified")
    parser.add_argument("workdir", type=Path, help="existing empty directory")
    parser.add_argument("--isolation", choices=("strict", "limits-only"), default="strict")
    arguments = parser.parse_args(argv)
    report = run(arguments.source, arguments.workdir, isolation=arguments.isolation)
    print(json.dumps(report, sort_keys=True))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
