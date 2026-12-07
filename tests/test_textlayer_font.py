"""Fixed-directory glyphless font fallback."""

import pytest

from iceshelf_capture import native_textlayer


@pytest.mark.parametrize("size", [0, 1024 * 1024 + 1])
def test_invalid_font_does_not_hide_later_directory(tmp_path, monkeypatch, size):
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    (first / "pdf.ttf").write_bytes(b"x" * size)
    (second / "pdf.ttf").write_bytes(b"valid later font")
    monkeypatch.setattr(native_textlayer, "TESSDATA_PATHS", (first, second))
    assert native_textlayer.font_data() == b"valid later font"
