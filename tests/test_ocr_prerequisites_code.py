"""A missing OCR prerequisite of the host is not a rejected document (#76)."""

import ctypes
import json
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from iceshelf_capture import _worker, ocr_data
from iceshelf_capture.cli import app
from iceshelf_capture.diagnostics import error_report
from iceshelf_capture.errors import CaptureError, IsolationError
from iceshelf_capture.models_recognition import OCRRules, RecognitionProfile
from iceshelf_capture.recognition import recognize_pdf
from iceshelf_capture.worker_protocol import WorkerFailure
from tests.batch_helpers import make_input

PROFILE = RecognitionProfile(name="ocr", revision=1, ocr=OCRRules(languages=("nonexistent",)))
DETAILS = (
    ocr_data.MISSING_LANGUAGE,
    ocr_data.ENGINE_FAILED,
    ocr_data.INVALID_FONT,
)


def test_missing_language_data_is_reported_to_the_operator(tmp_path):
    source = make_input(tmp_path / "scan.pdf", "A")
    with pytest.raises(IsolationError) as caught:
        recognize_pdf(source, PROFILE)
    report = error_report(caught.value)
    assert (report.code, report.action) == ("OCR_UNAVAILABLE", "operator")
    assert "language data" in report.message and "PDF" not in report.message


def test_the_command_line_reports_the_same_code(tmp_path):
    source = make_input(tmp_path / "scan.pdf", "A")
    (tmp_path / "profile.json").write_text(PROFILE.model_dump_json())
    options = ["--profile", str(tmp_path / "profile.json"), "--output", str(tmp_path / "out.json")]
    result = CliRunner().invoke(app, ["--error-format", "json", "recognize", str(source), *options])
    assert result.exit_code == 1
    report = json.loads(result.stderr.splitlines()[-1])
    assert (report["code"], report["action"]) == ("OCR_UNAVAILABLE", "operator")


@pytest.mark.parametrize("detail", DETAILS)
def test_the_worker_classifies_every_host_condition(detail):
    assert _worker.rejection(CaptureError(detail)) == WorkerFailure(
        code="OCR_UNAVAILABLE", detail=detail
    )


def test_other_rejections_stay_with_the_document():
    encrypted = "Encrypted PDFs are not supported in this slice."
    assert _worker.rejection(CaptureError(encrypted)).code == "INPUT_REJECTED"
    assert _worker.rejection(CaptureError("anything else")) == WorkerFailure(code="INPUT_REJECTED")


@pytest.mark.parametrize(
    ("code", "detail"),
    [
        ("OCR_UNAVAILABLE", None),
        ("OCR_UNAVAILABLE", "OCR recognition failed."),
        ("INPUT_REJECTED", ocr_data.MISSING_LANGUAGE),
    ],
)
def test_a_response_with_a_contradicting_detail_is_invalid(code, detail):
    with pytest.raises(ValueError):
        WorkerFailure(code=code, detail=detail)


def _missing(*_):
    raise OSError("libtesseract.so.5: cannot open shared object file")


@pytest.mark.tessdata
@pytest.mark.parametrize(
    "load", [_missing, lambda *_: SimpleNamespace()], ids=["no library", "no such function"]
)
def test_an_engine_library_that_does_not_load_is_a_host_condition(monkeypatch, load):
    from iceshelf_capture.native_tesseract import Tesseract

    monkeypatch.setattr(ctypes, "CDLL", load)
    with pytest.raises(CaptureError) as caught:
        Tesseract(("deu",))
    assert _worker.rejection(caught.value).code == "OCR_UNAVAILABLE"
