"""`iceshelf-capture readiness` (#25).

Exit 0 ready, 3 not ready, 2 usage error, 1 unexpected error.
"""

from pathlib import Path
from typing import Annotated

import typer

from iceshelf_capture.errors import CaptureError
from iceshelf_capture.models_readiness import Readiness
from iceshelf_capture.readiness import DEFAULT_TIMEOUT, _arguments, check_readiness


def _text(result: Readiness) -> None:
    typer.echo(result.status)
    for check in result.checks:
        name = check.check if check.target is None else f"{check.check} {check.target}"
        reason = "" if check.reason is None else f" ({check.reason})"
        typer.echo(f"{name}: {check.status}{reason}")


def register(app: typer.Typer) -> None:
    from iceshelf_capture.cli import _json, _run

    @app.command("readiness")
    def readiness_command(
        directory: Annotated[
            list[Path] | None,
            typer.Option(
                "--directory", help="Directory Capture writes to; repeatable. Needs a threshold."
            ),
        ] = None,
        min_free_bytes: Annotated[
            int | None,
            typer.Option(
                "--min-free-bytes", help="Free bytes each directory needs; Capture sets none."
            ),
        ] = None,
        ocr_language: Annotated[
            list[str] | None,
            typer.Option("--ocr-language", help="Tesseract language code, e.g. deu; repeatable."),
        ] = None,
        timeout: Annotated[
            float, typer.Option("--timeout", help="Bound for the whole check, in seconds.")
        ] = DEFAULT_TIMEOUT,
        as_json: Annotated[bool, typer.Option("--json", help="Emit readiness/1 JSON.")] = False,
    ) -> None:
        """Check strict isolation, the worker engines, and storage. Exit 0 ready, 3 not ready."""
        arguments = {
            "directories": directory or (),
            "min_free_bytes": min_free_bytes,
            "ocr_languages": ocr_language or (),
            "timeout": timeout,
        }
        try:
            _arguments(**arguments)
        except CaptureError as error:
            raise typer.BadParameter(str(error)) from None
        result = _run(lambda: check_readiness(**arguments))
        if as_json:
            _json(result.model_dump(mode="json"))
        else:
            _text(result)
        raise typer.Exit(0 if result.status == "ready" else 3)
