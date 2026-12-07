"""Run the native worker operations of an installed package on one PDF (#185, #190).

An inventory does not render anything, so it cannot show that an installation is usable: a PDFium
build that the package could not report failed ink measurement while ``iceshelf-capture inspect``
passed. This check runs the operations that rasterize, each in its own isolated worker under the
default limits:

    python native_smoke.py sample.pdf [--isolation strict] [--ocr eng]

The source is only read. One JSON line names the installed package versions, the engines the
workers reported, and ``PASS`` or the failure code per operation; no document text and no path
is printed. The exit status is 0 only if every operation passed.
"""

import argparse
import errno
import json
import sys
from collections.abc import Callable
from importlib import metadata
from pathlib import Path

from iceshelf_capture.blank_pages import measure_ink
from iceshelf_capture.core import inspect_pdf
from iceshelf_capture.errors import CaptureError, IsolationError
from iceshelf_capture.limits import IsolationMode
from iceshelf_capture.models_recognition import RecognitionProfile
from iceshelf_capture.page_images import render_page_image
from iceshelf_capture.recognition import recognize_pdf

PACKAGES = ("iceshelf-capture", "pypdfium2", "pikepdf", "pillow", "pydantic")
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def _ocr_profile(language: str) -> RecognitionProfile:
    return RecognitionProfile.model_validate_json(
        json.dumps(
            {
                "schema_version": "recognition-profile/1",
                "name": "native-smoke",
                "revision": 1,
                "dpi": 200,
                "ocr": {"languages": [language], "pages": "all", "min_confidence": 0.6},
            }
        )
    )


def run(source: Path, *, isolation: IsolationMode = "strict", ocr: str | None = None) -> dict:
    """Run every operation; a failure is recorded and the remaining operations still run."""
    engines: dict[str, dict] = {}
    operations: dict[str, str] = {}

    def attempt(name: str, call: Callable[[], str | None]) -> None:
        """``call`` returns a failure code, or None when the operation passed."""
        try:
            operations[name] = call() or "PASS"
        except IsolationError as error:
            operations[name] = error.code
        except CaptureError:
            operations[name] = "REJECTED"
        except OSError as error:
            # The errno name only: the text of an OSError carries the path.
            operations[name] = errno.errorcode.get(error.errno or 0, "OSError")

    def inspect() -> None:
        inspect_pdf(source, isolation=isolation)

    def ink() -> None:
        result = measure_ink(source, isolation=isolation)
        engines["ink"] = result.engine.model_dump(mode="json")

    def page_image() -> str | None:
        image = render_page_image(source, 1, dpi=100.0, longest_edge=512, isolation=isolation)
        return None if image.png.startswith(PNG_SIGNATURE) else "OUTPUT_INVALID"

    def read_text(language: str) -> str | None:
        result = recognize_pdf(source, _ocr_profile(language), isolation=isolation)
        # A page that hit a worker limit is not an error of recognize_pdf: it comes back as an
        # incomplete text source whose review names the code. One such page fails the check.
        for item in result.observations:
            if item.text_source is not None and item.text_source.status == "incomplete":
                return item.review[0] if item.review else "OUTPUT_INVALID"
        found = [item for item in result.observations if item.kind == "ocr_text"]
        if not found:
            return "OUTPUT_INVALID"
        engines["ocr"] = found[0].engine.model_dump(mode="json")
        return None

    attempt("inspect", inspect)
    attempt("ink", ink)
    attempt("page_image", page_image)
    if ocr is not None:
        attempt("ocr", lambda: read_text(ocr))
    return {
        "python": ".".join(str(part) for part in sys.version_info[:3]),
        "packages": {name: metadata.version(name) for name in PACKAGES},
        "isolation": isolation,
        "engines": engines,
        "operations": operations,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("source", type=Path, help="PDF to read; never modified")
    parser.add_argument("--isolation", choices=("strict", "limits-only"), default="strict")
    parser.add_argument(
        "--ocr",
        metavar="LANGUAGE",
        help="also read the pages with this Tesseract language; they must hold text",
    )
    arguments = parser.parse_args(argv)
    report = run(arguments.source, isolation=arguments.isolation, ocr=arguments.ocr)
    print(json.dumps(report, sort_keys=True))
    return 0 if set(report["operations"].values()) == {"PASS"} else 1


if __name__ == "__main__":
    sys.exit(main())
