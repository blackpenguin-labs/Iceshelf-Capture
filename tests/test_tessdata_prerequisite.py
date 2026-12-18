"""Host precondition for Tesseract-backed tests (#110)."""

from pathlib import Path

import pytest

from iceshelf_capture import ocr_data
from tests.prerequisite_helpers import missing_tessdata, require_tessdata, tessdata_reason

TESSDATA_FILES = ("deu.traineddata", "eng.traineddata", "osd.traineddata", "pdf.ttf")


def test_empty_lookup_reports_every_required_file(tmp_path, monkeypatch):
    monkeypatch.setattr(ocr_data, "TESSDATA_PATHS", (tmp_path,))
    assert missing_tessdata() == list(TESSDATA_FILES)


def test_local_run_skips_with_the_shared_reason(tmp_path, monkeypatch):
    monkeypatch.setattr(ocr_data, "TESSDATA_PATHS", (tmp_path,))
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("ICESHELF_CAPTURE_REQUIRE_PREREQUISITES", raising=False)
    reason = tessdata_reason()
    assert reason is not None
    assert reason.startswith("Tesseract data missing: deu.traineddata, eng.traineddata")
    assert str(tmp_path) in reason
    with pytest.raises(pytest.skip.Exception) as skipped:
        require_tessdata()
    assert str(skipped.value) == reason


def test_ci_run_fails_with_the_shared_reason(tmp_path, monkeypatch):
    monkeypatch.setattr(ocr_data, "TESSDATA_PATHS", (tmp_path,))
    monkeypatch.setenv("CI", "true")
    monkeypatch.delenv("ICESHELF_CAPTURE_REQUIRE_PREREQUISITES", raising=False)
    reason = tessdata_reason()
    assert reason is not None
    with pytest.raises(pytest.fail.Exception) as failed:
        require_tessdata()
    assert str(failed.value) == reason


def test_required_local_run_fails_with_the_shared_reason(tmp_path, monkeypatch):
    monkeypatch.setattr(ocr_data, "TESSDATA_PATHS", (tmp_path,))
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("ICESHELF_CAPTURE_REQUIRE_PREREQUISITES", "1")
    reason = tessdata_reason()
    assert reason is not None
    with pytest.raises(pytest.fail.Exception) as failed:
        require_tessdata()
    assert str(failed.value) == reason


@pytest.mark.parametrize("required", ["0", "1"])
def test_complete_lookup_is_accepted(tmp_path, monkeypatch, required):
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("ICESHELF_CAPTURE_REQUIRE_PREREQUISITES", required)
    for name in TESSDATA_FILES:
        (tmp_path / name).write_bytes(b"stub")
    monkeypatch.setattr(ocr_data, "TESSDATA_PATHS", (tmp_path,))
    assert missing_tessdata() == []
    assert tessdata_reason() is None
    require_tessdata()


def test_preflight_script_uses_the_resolver_directories():
    script = Path(__file__).resolve().parents[1] / "scripts" / "isolation-preflight.sh"
    lines = [line for line in script.read_text().splitlines() if line.startswith("TESSDATA_DIRS=")]
    assert len(lines) == 1
    listed = lines[0].removeprefix("TESSDATA_DIRS=").strip('"').split()
    assert listed == [str(directory) for directory in ocr_data.TESSDATA_PATHS]


def test_languages_and_font_may_live_in_different_directories(tmp_path, monkeypatch):
    first, second = tmp_path / "a", tmp_path / "b"
    first.mkdir()
    second.mkdir()
    for name in ("deu.traineddata", "eng.traineddata"):
        (first / name).write_bytes(b"stub")
    (second / "osd.traineddata").write_bytes(b"stub")
    (second / "pdf.ttf").write_bytes(b"stub")
    monkeypatch.setattr(ocr_data, "TESSDATA_PATHS", (first, second))
    assert missing_tessdata() == []


def test_font_outside_the_accepted_size_counts_as_missing(tmp_path, monkeypatch):
    for name in TESSDATA_FILES[:3]:
        (tmp_path / name).write_bytes(b"stub")
    (tmp_path / "pdf.ttf").write_bytes(b"")
    monkeypatch.setattr(ocr_data, "TESSDATA_PATHS", (tmp_path,))
    assert missing_tessdata() == ["pdf.ttf"]
