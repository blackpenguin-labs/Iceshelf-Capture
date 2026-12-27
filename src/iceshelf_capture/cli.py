"""Small CLI adapter; application functions are independent of Typer."""

import json
import re
import signal
import threading
from collections.abc import Callable
from contextvars import ContextVar
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any

import typer
from pydantic import Field, TypeAdapter, ValidationError

from iceshelf_capture import __version__, limits
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.cli_errors import InvalidPlan, render
from iceshelf_capture.control_files import read_control_file
from iceshelf_capture.core import (
    CaptureError,
    apply_plan,
    create_plan,
    inspect_features,
    inspect_pdf,
    write_new_json,
)
from iceshelf_capture.diagnostics import error_report
from iceshelf_capture.models import ProcessingPlan
from iceshelf_capture.models_batch import BatchPlan, PlanV3

apply_plan_adapter = TypeAdapter(
    Annotated[ProcessingPlan | BatchPlan, Field(discriminator="schema_version")]
)

app = typer.Typer(
    no_args_is_help=True, help="Local PDF processing with explicit, verifiable plans."
)
plan_app = typer.Typer(no_args_is_help=True, help="Create an explicit processing plan.")
app.add_typer(plan_app, name="plan")


def _version(value: bool) -> None:
    if value:
        typer.echo(__version__)
        raise typer.Exit()


class ErrorFormat(StrEnum):
    text = "text"
    json = "json"


# Set by the callback on every invocation, read where a failure is reported.
_error_format: ContextVar[ErrorFormat] = ContextVar("error_format", default=ErrorFormat.text)


def _terminate(number: int, frame: object) -> None:
    """Leave through the context managers, so that private staging directories are removed."""
    signal.signal(number, signal.SIG_IGN)  # a second signal must not cut the cleanup short
    raise SystemExit(128 + number)


def _exit_on_sigterm(context: typer.Context) -> None:
    """Like SIGINT, SIGTERM ends a command only after its cleanup (exit 143).

    Commands with a handler of their own (promote, ingest, mail-receive, escl-*) replace this
    one while they run. An ignored SIGTERM stays ignored.
    """
    if (
        threading.current_thread() is threading.main_thread()
        and signal.getsignal(signal.SIGTERM) is signal.SIG_DFL
    ):
        signal.signal(signal.SIGTERM, _terminate)
        context.call_on_close(lambda: signal.signal(signal.SIGTERM, signal.SIG_DFL))


@app.callback()
def main(
    context: typer.Context,
    version: Annotated[
        bool, typer.Option("--version", callback=_version, is_eager=True, help="Show version.")
    ] = False,
    error_format: Annotated[
        ErrorFormat,
        typer.Option(
            "--error-format",
            help="Failure report on stderr: an 'Error:' line, or one error/1 JSON line.",
        ),
    ] = ErrorFormat.text,
) -> None:
    _error_format.set(error_format)
    _exit_on_sigterm(context)


def _json_errors() -> bool:
    return _error_format.get() is ErrorFormat.json


def _framework(error: BaseException) -> bool:
    """Exit, abort, and usage errors of the CLI framework (Click in older Typer releases)."""
    return any(
        cls.__module__.partition(".")[0] in ("typer", "click") for cls in type(error).__mro__
    )


def _report(error: BaseException) -> None:
    """One failure line on stderr; with ``--error-format json`` the error/1 report (#187)."""
    if _json_errors():
        report = error_report(error).model_dump(mode="json")
        # ASCII only: the line must survive any stream encoding.
        typer.echo(json.dumps(report, ensure_ascii=True, allow_nan=False), err=True)
    else:
        typer.echo(f"Error: {render(error)}", err=True)


def _run(action: Callable[[], Any]) -> Any:
    try:
        return action()
    except (CaptureError, ValidationError, OSError) as exc:
        _report(exc)
        raise typer.Exit(code=1) from None
    except Exception as exc:
        # The text format keeps the traceback of an unexpected error; the JSON format
        # reports INTERNAL with the type name only and never the exception text.
        if _framework(exc) or not _json_errors():
            raise
        _report(exc)
        raise typer.Exit(code=1) from None


def _plan_file[T](validate: Callable[[], T]) -> T:
    """A plan file that fails its schema is ``PLAN_INVALID``, with the validation text."""
    try:
        return validate()
    except ValidationError as exc:
        raise InvalidPlan(exc) from None


def _json(value: dict[str, Any]) -> None:
    typer.echo(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False))


class IsolationChoice(StrEnum):
    strict = "strict"
    limits_only = "limits-only"


def _isolation(choice: IsolationChoice | None) -> limits.IsolationMode:
    mode = choice.value if choice is not None else limits.DEFAULT_MODE
    if mode == "limits-only":
        typer.echo("Warning: limits-only isolation is for trusted local input only.", err=True)
    return mode


IsolationOption = Annotated[
    IsolationChoice | None,
    typer.Option("--isolation", help="Native worker isolation.", show_default="strict"),
]


@app.command("inspect")
def inspect_command(
    input_path: Annotated[Path, typer.Argument(help="Source PDF; read only.")],
    as_json: Annotated[bool, typer.Option("--json", help="Machine-readable inventory.")] = False,
    features: Annotated[bool, typer.Option("--features", help="PDF features as JSON.")] = False,
    isolation: IsolationOption = None,
) -> None:
    mode = _isolation(isolation)
    if features:
        observations = _run(lambda: inspect_features(input_path, isolation=mode))
        _json(observations.model_dump(mode="json"))
        return
    inventory = _run(lambda: inspect_pdf(input_path, isolation=mode))
    if as_json:
        _json(inventory.model_dump(mode="json"))
    else:
        typer.echo(f"SHA-256: {inventory.source.sha256}")
        typer.echo(f"Bytes: {inventory.source.size_bytes}; pages: {inventory.source.page_count}")
        for page in inventory.pages:
            typer.echo(
                f"{page.page_number}: {page.media_box}; clockwise {page.rotation_clockwise}°"
            )


_DECIMAL = re.compile(r"[0-9]+", re.ASCII)


def _number(text: str) -> int:
    # int() also accepts signs, underscores, whitespace and non-ASCII digits.
    if not _DECIMAL.fullmatch(text):
        raise ValueError(text)
    return int(text)


def _rotations(values: list[str]) -> tuple[tuple[int, int], ...]:
    result = []
    for value in values:
        try:
            page, delta = value.split(":")
            result.append((_number(page), _number(delta)))
        except ValueError:
            raise CaptureError("Use --rotate PAGE:DEGREES, for example --rotate 2:90.") from None
    return tuple(result)


def _order(value: str | None) -> tuple[int, ...] | None:
    if value is None:
        return None
    try:
        return tuple(_number(page) for page in value.split(","))
    except ValueError:
        raise CaptureError(
            "Use --order with comma-separated page numbers, for example 3,1,2."
        ) from None


def _exclusions(values: list[str] | None) -> tuple[tuple[int, str], ...] | None:
    if values is None:
        return None
    result = []
    for value in values:
        try:
            page, reason = value.split(":", 1)
            result.append((_number(page), reason))
        except ValueError:
            raise CaptureError(
                "Use --exclude PAGE:REASON, for example --exclude 2:blank."
            ) from None
    return tuple(result)


@plan_app.command("create")
def plan_create_command(
    input_path: Annotated[Path, typer.Argument(help="Source PDF.")],
    output: Annotated[Path, typer.Option("--output", help="New plan JSON; never overwritten.")],
    rotate: Annotated[
        list[str] | None,
        typer.Option("--rotate", help="1-based PAGE:90|180|270, clockwise; repeatable."),
    ] = None,
    order: Annotated[
        str | None, typer.Option("--order", help="Output order as comma-separated source pages.")
    ] = None,
    exclude: Annotated[
        list[str] | None, typer.Option("--exclude", help="1-based PAGE:REASON; repeatable.")
    ] = None,
    isolation: IsolationOption = None,
) -> None:
    mode = _isolation(isolation)

    def action() -> ProcessingPlan:
        plan = create_plan(
            input_path,
            _rotations(rotate or []),
            order=_order(order),
            exclusions=_exclusions(exclude),
            isolation=mode,
        )
        write_new_json(output, plan.model_dump(mode="json"))
        return plan

    plan = _run(action)
    _json({"plan_file": str(output), "plan_digest": plan.plan_digest})


@app.command("apply")
def apply_command(
    plan_file: Annotated[Path, typer.Argument(help="Explicitly selected plan JSON.")],
    input_path: Annotated[
        list[Path], typer.Option("--input", help="Originals in plan order. Repeat for batch plans.")
    ],
    output_dir: Annotated[Path, typer.Option("--output-dir", help="New result directory.")],
    isolation: IsolationOption = None,
    resume: Annotated[bool, typer.Option("--resume", help="Resume an interrupted run.")] = False,
) -> None:
    mode = _isolation(isolation)

    def action() -> dict[str, Any]:
        data = read_control_file(plan_file, 8 * limits.MiB)
        if len(data) > 8 * limits.MiB:
            raise CaptureError("Plan exceeds 8388608 bytes (8 MiB maximum).", code="PLAN_INVALID")
        plan = _plan_file(lambda: apply_plan_adapter.validate_json(data))
        if isinstance(plan, PlanV3):
            batch_manifest = apply_batch_plan(
                plan, input_path, output_dir, isolation=mode, resume=resume
            )
            return {
                "output_dir": str(output_dir),
                "complete": True,
                "output_files": [item.file_name for item in batch_manifest.outputs],
                "plan_digest": batch_manifest.plan_digest,
            }
        if len(input_path) != 1:
            raise CaptureError("plan/1 and plan/2 require exactly one --input.", code="PLAN_STALE")
        manifest = apply_plan(plan, input_path[0], output_dir, isolation=mode, resume=resume)
        return {
            "output_dir": str(output_dir),
            "complete": True,
            "output_sha256": manifest.output_sha256,
            "plan_digest": manifest.plan_digest,
        }

    _json(_run(action))


# Registered last: cli_batch imports helpers from this module.
from iceshelf_capture.cli_batch import register as _register_batch  # noqa: E402

_register_batch(plan_app)

from iceshelf_capture.cli_status import register as _register_status  # noqa: E402

_register_status(app)

from iceshelf_capture.cli_recognition import register as _register_recognition  # noqa: E402

_register_recognition(app)

from iceshelf_capture.cli_proposals import register as _register_proposals  # noqa: E402

_register_proposals(app)

from iceshelf_capture.cli_textlayer import register as _register_textlayer  # noqa: E402

_register_textlayer(app)

from iceshelf_capture.cli_ingest import register as _register_ingest  # noqa: E402

_register_ingest(app)

from iceshelf_capture.cli_promote import register as _register_promote  # noqa: E402

_register_promote(app)

from iceshelf_capture.cli_escl import register as _register_escl  # noqa: E402

_register_escl(app)

from iceshelf_capture.cli_mail import register as _register_mail  # noqa: E402

_register_mail(app)

from iceshelf_capture.cli_storage import register as _register_storage  # noqa: E402

_register_storage(app)

from iceshelf_capture.cli_readiness import register as _register_readiness  # noqa: E402

_register_readiness(app)
