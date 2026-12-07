"""`iceshelf-capture readiness`: exit 0 ready, 3 not ready, 2 usage error (#25)."""

import json

import pytest
from typer.testing import CliRunner

from iceshelf_capture import isolation_linux
from iceshelf_capture.cli import app
from iceshelf_capture.models_readiness import Readiness
from tests.readiness_helpers import require_strict_host

runner = CliRunner()


def readiness_json(arguments: list[str]):
    result = runner.invoke(app, ["readiness", "--json", *arguments])
    return result, Readiness.model_validate_json(result.stdout)


def test_a_ready_host_exits_zero_with_the_readiness_document(tmp_path):
    require_strict_host()
    result, document = readiness_json(["--directory", str(tmp_path), "--min-free-bytes", "0"])
    assert result.exit_code == 0, result.output
    assert document.status == "ready"
    assert [(check.check, check.status) for check in document.checks][-1] == ("storage", "ok")
    assert str(tmp_path) not in result.stdout


def test_an_unmet_threshold_exits_three(tmp_path):
    require_strict_host()
    result, document = readiness_json(
        ["--directory", str(tmp_path), "--min-free-bytes", str(2**62), "--timeout", "60"]
    )
    assert result.exit_code == 3
    assert document.status == "not_ready"
    assert (document.checks[-1].status, document.checks[-1].reason) == (
        "failed",
        "below_threshold",
    )


def test_unavailable_isolation_is_a_state_not_an_error(monkeypatch):
    isolation_linux._probe.cache_clear()
    monkeypatch.setattr(isolation_linux.shutil, "which", lambda _: None)
    try:
        result = runner.invoke(app, ["--error-format", "json", "readiness", "--json"])
    finally:
        isolation_linux._probe.cache_clear()
    assert result.exit_code == 3
    document = json.loads(result.stdout)
    assert document["checks"][0] == {
        "check": "isolation",
        "target": None,
        "status": "failed",
        "reason": "isolation_unavailable",
    }
    assert "error/1" not in result.output


def test_the_text_form_names_the_status_and_one_line_per_check(tmp_path):
    require_strict_host()
    missing = tmp_path / "missing"
    result = runner.invoke(app, ["readiness", "--directory", str(missing), "--min-free-bytes", "0"])
    assert result.exit_code == 3
    assert result.stdout.splitlines() == [
        "not_ready",
        "isolation: ok",
        "pdfium: ok",
        "qpdf: ok",
        "zxing: ok",
        "tesseract: skipped (not_requested)",
        "storage 1: failed (directory_missing)",
    ]


@pytest.mark.parametrize("error_format", ["text", "json"])
@pytest.mark.parametrize(
    "arguments",
    [
        ["--directory", "/srv"],
        ["--min-free-bytes", "0"],
        ["--directory", "/srv", "--min-free-bytes", "-1"],
        ["--ocr-language", "../eng"],
        ["--ocr-language", "eng", "--ocr-language", "eng"],
        ["--timeout", "0"],
        ["--timeout", "601"],
        ["--unknown"],
    ],
)
def test_usage_errors_exit_two_before_any_check(arguments, error_format, monkeypatch):
    from iceshelf_capture import readiness

    monkeypatch.setattr(readiness, "run_worker", lambda *a, **k: pytest.fail("worker started"))
    result = runner.invoke(app, ["--error-format", error_format, "readiness", *arguments])
    assert result.exit_code == 2, result.output
    assert result.stdout == ""
