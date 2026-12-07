"""The native-operation check that a fresh installation runs outside the source tree (#185)."""

import json
from types import SimpleNamespace

import pytest

from examples import native_smoke
from iceshelf_capture import blank_pages, limits
from iceshelf_capture.errors import IsolationError


def test_the_rendering_operations_pass_and_name_their_engine(source):
    report = native_smoke.run(source, isolation=limits.DEFAULT_MODE)
    assert report["operations"] == {"inspect": "PASS", "ink": "PASS", "page_image": "PASS"}
    assert report["engines"]["ink"]["name"] == "pdfium"
    assert report["isolation"] == limits.DEFAULT_MODE
    assert set(report["packages"]) == set(native_smoke.PACKAGES)


@pytest.mark.tessdata
def test_ocr_is_checked_on_request_without_printing_document_text(source, capsys):
    status = native_smoke.main([str(source), "--isolation", limits.DEFAULT_MODE, "--ocr", "eng"])
    output = capsys.readouterr().out
    report = json.loads(output)
    assert status == 0
    assert len(output.splitlines()) == 1
    assert report["operations"]["ocr"] == "PASS"
    assert report["engines"]["ocr"]["name"] == "tesseract"
    assert "SYNTHETIC" not in output


def test_a_failing_operation_is_named_and_does_not_hide_the_others(source, monkeypatch, capsys):
    """The #185 shape: inventory passes while one rendering operation fails in its worker."""

    def crash(path, *, isolation=None):
        raise IsolationError("WORKER_CRASH")

    monkeypatch.setattr(native_smoke, "measure_ink", crash)
    status = native_smoke.main([str(source), "--isolation", limits.DEFAULT_MODE])
    report = json.loads(capsys.readouterr().out)
    assert status == 1
    assert report["operations"] == {
        "inspect": "PASS",
        "ink": "WORKER_CRASH",
        "page_image": "PASS",
    }
    assert "ink" not in report["engines"]
    assert blank_pages.measure_ink is not crash


def _recognized(*text_sources):
    """A recognition result with one read line and the given per-page text sources."""
    engine = SimpleNamespace(model_dump=lambda mode: {"name": "tesseract"})
    line = SimpleNamespace(kind="ocr_text", text_source=None, review=(), engine=engine)
    pages = [
        SimpleNamespace(
            kind="text_source", text_source=SimpleNamespace(status=status), review=review
        )
        for status, review in text_sources
    ]
    return SimpleNamespace(observations=(line, *pages))


def test_a_page_that_hit_a_worker_limit_fails_the_ocr_check(source, monkeypatch):
    """recognize_pdf reports such a page as incomplete evidence, not as an exception."""
    result = _recognized(("complete", ()), ("incomplete", ("RESOURCE_LIMIT",)))
    monkeypatch.setattr(native_smoke, "recognize_pdf", lambda *args, **kwargs: result)
    report = native_smoke.run(source, isolation=limits.DEFAULT_MODE, ocr="eng")
    assert report["operations"]["ocr"] == "RESOURCE_LIMIT"
    assert "ocr" not in report["engines"]


def test_complete_pages_pass_the_ocr_check(source, monkeypatch):
    """Positive control for the stub above."""
    result = _recognized(("complete", ()), ("not_required", ()))
    monkeypatch.setattr(native_smoke, "recognize_pdf", lambda *args, **kwargs: result)
    report = native_smoke.run(source, isolation=limits.DEFAULT_MODE, ocr="eng")
    assert report["operations"]["ocr"] == "PASS"


def test_a_missing_source_reports_the_errno_name_without_its_path(tmp_path, capsys):
    missing = tmp_path / "private-client.pdf"
    status = native_smoke.main([str(missing), "--isolation", limits.DEFAULT_MODE, "--ocr", "eng"])
    output = capsys.readouterr()
    report = json.loads(output.out)
    assert status == 1
    assert set(report["operations"].values()) == {"ENOENT"}
    assert "private-client" not in output.out + output.err


def test_an_unreadable_source_fails_every_operation(tmp_path, capsys):
    source = tmp_path / "broken.pdf"
    source.write_bytes(b"not a pdf")
    status = native_smoke.main([str(source), "--isolation", limits.DEFAULT_MODE])
    report = json.loads(capsys.readouterr().out)
    assert status == 1
    assert set(report["operations"].values()) == {"INPUT_REJECTED"}
    assert source.read_bytes() == b"not a pdf"
