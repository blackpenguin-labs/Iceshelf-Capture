"""Policy for tests that require optional local host capabilities."""

import os
from pathlib import Path
from typing import NoReturn

import pytest

from iceshelf_capture import ocr_data

TESSDATA_LANGUAGES = ("deu", "eng", "osd")


def skip_or_fail(reason: str) -> NoReturn:
    """Fail on CI or when requested; otherwise skip missing host prerequisites."""
    if (
        os.environ.get("CI") == "true"
        or os.environ.get("ICESHELF_CAPTURE_REQUIRE_PREREQUISITES") == "1"
    ):
        pytest.fail(reason)
    pytest.skip(reason)


def _usable(path: Path, *, max_bytes: int | None = None) -> bool:
    if not path.is_file() or path.is_symlink():
        return False
    return max_bytes is None or 1 <= path.stat().st_size <= max_bytes


def missing_tessdata(languages: tuple[str, ...] = TESSDATA_LANGUAGES) -> list[str]:
    """Names the fixed Tesseract lookup cannot resolve, in reporting order.

    Mirrors the code: ocr_data.language_data resolves each profile's languages and `osd`
    in separate calls, and native_textlayer.font_data accepts a pdf.ttf of 1 byte to 1 MiB.
    """
    directories = ocr_data.TESSDATA_PATHS
    missing = [
        f"{language}.traineddata"
        for language in languages
        if not any(_usable(directory / f"{language}.traineddata") for directory in directories)
    ]
    if not any(_usable(directory / "pdf.ttf", max_bytes=1024 * 1024) for directory in directories):
        missing.append("pdf.ttf")
    return missing


def tessdata_reason() -> str | None:
    """The shared skip/fail message, or None when the fixed lookup is complete."""
    missing = missing_tessdata()
    if not missing:
        return None
    looked_in = ", ".join(str(directory) for directory in ocr_data.TESSDATA_PATHS)
    return f"Tesseract data missing: {', '.join(missing)} (looked in {looked_in})"


def require_tessdata() -> None:
    """Apply the shared precondition for Tesseract-backed tests."""
    reason = tessdata_reason()
    if reason is not None:
        skip_or_fail(reason)
