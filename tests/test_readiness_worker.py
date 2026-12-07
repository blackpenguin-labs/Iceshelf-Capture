"""The worker part of readiness/1: strict isolation and the engines of one real job (#25).

Every case runs the readiness job through the normal launcher. Faults come from the real
host conditions or from the worker's own test operations, never from a faked result.
"""

import importlib.util
import json
import subprocess
import sys
import time

import pytest

from iceshelf_capture import isolation_linux, readiness, worker_runner
from iceshelf_capture.native_raster import pdfium_engine
from iceshelf_capture.readiness import check_readiness
from tests.readiness_helpers import inject_fault, require_strict_host, summary

ENGINES_OK = [
    ("isolation", None, "ok", None),
    ("pdfium", None, "ok", None),
    ("qpdf", None, "ok", None),
    ("zxing", None, "ok", None),
]
NOT_RUN = [
    ("pdfium", None, "skipped", "no_worker_result"),
    ("qpdf", None, "skipped", "no_worker_result"),
    ("zxing", None, "skipped", "no_worker_result"),
    ("tesseract", None, "skipped", "not_requested"),
]


def test_a_provisioned_host_is_ready_and_reports_the_worker_engines(tmp_path):
    require_strict_host()
    result = check_readiness([tmp_path], min_free_bytes=0)
    assert result.status == "ready"
    assert summary(result) == [
        *ENGINES_OK,
        ("tesseract", None, "skipped", "not_requested"),
        ("storage", 1, "ok", None),
    ]
    engines = {engine.name: engine for engine in result.engines}
    assert {"pdfium", "pypdfium2", "pikepdf", "qpdf", "zxing-cpp"} <= set(engines)
    # The strict worker reports the same PDFium identity that ink and OCR results record.
    assert engines["pdfium"] == pdfium_engine()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.tessdata
def test_requested_ocr_languages_initialize_tesseract():
    require_strict_host()
    result = check_readiness(ocr_languages=("deu", "eng", "osd"))
    assert result.status == "ready"
    assert summary(result)[4:] == [
        ("tesseract", None, "ok", None),
        ("tessdata", 1, "ok", None),
        ("tessdata", 2, "ok", None),
        ("tessdata", 3, "ok", None),
    ]
    tesseract = next(engine for engine in result.engines if engine.name == "tesseract")
    assert tesseract.version.startswith("5.")
    assert tesseract.parameters["languages"] == "deu+eng+osd"
    assert all(len(tesseract.parameters[code]) == 64 for code in ("deu", "eng", "osd"))


@pytest.mark.tessdata
def test_a_missing_tessdata_language_is_not_ready_and_named_by_its_number():
    require_strict_host()
    result = check_readiness(ocr_languages=("eng", "zzz"))
    assert result.status == "not_ready"
    assert summary(result) == [
        *ENGINES_OK,
        ("tesseract", None, "failed", "tessdata_missing"),
        ("tessdata", 1, "ok", None),
        ("tessdata", 2, "failed", "tessdata_missing"),
    ]
    assert "zzz" not in result.model_dump_json()


def test_unavailable_isolation_is_not_ready_without_an_exception(tmp_path, monkeypatch):
    isolation_linux._probe.cache_clear()
    monkeypatch.setattr(isolation_linux.shutil, "which", lambda _: None)
    try:
        result = check_readiness([tmp_path], min_free_bytes=0, ocr_languages=("eng",))
    finally:
        isolation_linux._probe.cache_clear()
    assert result.status == "not_ready"
    assert summary(result) == [
        ("isolation", None, "failed", "isolation_unavailable"),
        *NOT_RUN[:3],
        ("tesseract", None, "skipped", "no_worker_result"),
        ("tessdata", 1, "skipped", "no_worker_result"),
        ("storage", 1, "ok", None),
    ]
    assert result.engines == ()


def test_a_worker_that_resolves_other_packages_is_an_installation_mismatch(monkeypatch):
    find_spec = importlib.util.find_spec
    monkeypatch.setattr(
        importlib.util, "find_spec", lambda name: None if name == "pikepdf" else find_spec(name)
    )
    result = check_readiness()
    assert summary(result) == [("isolation", None, "failed", "installation_mismatch"), *NOT_RUN]


def test_a_worker_without_its_own_confinement_is_not_enforced_isolation(monkeypatch):
    """The worker's observations decide, not the mode the parent asked for."""

    def unconfined(request, *, mode, limits, **launch):
        return worker_runner.run_worker(request, mode="limits-only", limits=limits, **launch)

    monkeypatch.setattr(readiness, "run_worker", unconfined)
    result = check_readiness()
    assert result.status == "not_ready"
    assert summary(result) == [
        ("isolation", None, "failed", "isolation_not_enforced"),
        *ENGINES_OK[1:],
        ("tesseract", None, "skipped", "not_requested"),
    ]


def test_a_crashing_worker_is_not_ready(monkeypatch, tmp_path):
    require_strict_host()
    inject_fault(monkeypatch, "crash")
    result = check_readiness([tmp_path], min_free_bytes=0)
    assert summary(result) == [
        ("isolation", None, "failed", "worker_crash"),
        *NOT_RUN,
        ("storage", 1, "ok", None),
    ]


def test_a_hanging_worker_is_bounded_by_the_timeout(monkeypatch):
    require_strict_host()
    inject_fault(monkeypatch, "sleep")
    started = time.monotonic()
    result = check_readiness(timeout=2)
    # The injected worker sleeps for an hour; the generous bound only shows it was cut off.
    assert time.monotonic() - started < 32
    assert summary(result) == [("isolation", None, "failed", "worker_timeout"), *NOT_RUN]


def test_a_timeout_the_strict_worker_cannot_meet_is_not_ready():
    require_strict_host()
    # No fault: starting the sandbox and the interpreter takes far longer than 1 ms.
    result = check_readiness(timeout=0.001)
    assert summary(result) == [("isolation", None, "failed", "worker_timeout"), *NOT_RUN]


def test_the_report_carries_no_host_path(tmp_path):
    require_strict_host()
    marker = "private-host-directory-marker"
    present, missing = tmp_path / marker, tmp_path / f"{marker}-missing"
    present.mkdir()
    result = check_readiness([present, missing], min_free_bytes=0, ocr_languages=("eng",))
    text = result.model_dump_json()
    assert summary(result)[-2:] == [
        ("storage", 1, "ok", None),
        ("storage", 2, "failed", "directory_missing"),
    ]
    for private in (marker, str(tmp_path), "/tmp", "/home", "/job", "/usr"):
        assert private not in text
    assert json.loads(text)["schema_version"] == "readiness/1"


def test_the_parent_imports_no_pdf_or_imaging_library():
    """ADR 0002: a fresh interpreter, since this test process already imported the engines."""
    script = (
        "import sys\n"
        "from iceshelf_capture.readiness import check_readiness\n"
        "result = check_readiness()\n"
        "native = {'pikepdf', 'pypdfium2', 'pypdfium2_raw', 'PIL', 'zxingcpp', 'numpy'}\n"
        "print(sorted(native & {name.split('.')[0] for name in sys.modules}))\n"
    )
    process = subprocess.run(
        [sys.executable, "-I", "-c", script], capture_output=True, text=True, timeout=120
    )
    assert process.returncode == 0, process.stderr
    assert process.stdout.strip() == "[]"
