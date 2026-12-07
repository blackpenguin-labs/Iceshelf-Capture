"""Fixed distribution tessdata discovery; safe to import without a native runtime."""

from pathlib import Path

from iceshelf_capture.errors import CaptureError
from iceshelf_capture.publication import sha256

TESSDATA_PATHS = (
    Path("/usr/share/tessdata"),
    Path("/usr/share/tesseract-ocr/5/tessdata"),
    Path("/usr/share/tesseract-ocr/4.00/tessdata"),
)
MISSING_LANGUAGE = "Requested OCR language data is missing."


def language_data(languages: tuple[str, ...]) -> tuple[Path, dict[str, str]]:
    for directory in TESSDATA_PATHS:
        files = [directory / f"{language}.traineddata" for language in languages]
        if all(path.is_file() and not path.is_symlink() for path in files):
            return directory, {
                language: sha256(path.read_bytes())
                for language, path in zip(languages, files, strict=True)
            }
    raise CaptureError(MISSING_LANGUAGE)
