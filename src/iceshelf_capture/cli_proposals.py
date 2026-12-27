"""CLI adapter for non-executing, profile/policy-bound document proposals."""

import signal
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated

import typer
from pydantic import ValidationError

from iceshelf_capture.blank_pages import measure_ink
from iceshelf_capture.control_files import read_control_file
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.models_blank import BlankPolicy, InkSet
from iceshelf_capture.models_boundary import BoundaryPolicy, BoundarySet, load_boundary_set
from iceshelf_capture.models_observation import ObservationSet
from iceshelf_capture.models_recognition import load_profile
from iceshelf_capture.proposals import propose
from iceshelf_capture.publication import write_new_json


@contextmanager
def _stop_signals_deferred() -> Iterator[None]:
    """Deliver SIGTERM and SIGINT only after the block: both files are published, or neither.

    A signal mask would hold for this thread only, while the system may deliver the signal to
    another one; Python then runs the handler here all the same.
    """
    if threading.current_thread() is not threading.main_thread():
        yield  # Python runs signal handlers in the main thread only
        return
    received: list[int] = []
    previous = {
        number: handler
        for number in (signal.SIGTERM, signal.SIGINT)
        if (handler := signal.getsignal(number)) not in (signal.SIG_IGN, None)
    }
    try:
        for number in previous:
            signal.signal(number, lambda number, frame: received.append(number))
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
        if received:
            signal.raise_signal(received[0])


def _load_boundary(path: Path, model):
    data = read_control_file(path, 8 * 1024 * 1024)
    if len(data) > 8 * 1024 * 1024:
        raise CaptureError("Boundary artifact exceeds 8 MiB.", code="SCHEMA_INVALID")
    if model is BoundarySet:
        return load_boundary_set(data)
    try:
        return model.model_validate_json(data)
    except ValidationError:
        raise CaptureError("Invalid boundary artifact schema.", code="SCHEMA_INVALID") from None


def register(app: typer.Typer) -> None:
    from iceshelf_capture.cli import IsolationOption, _isolation, _json, _run

    @app.command("ink")
    def ink_command(
        source: Annotated[Path, typer.Argument(help="Source PDF; read only.")],
        output: Annotated[Path, typer.Option("--output")],
        isolation: IsolationOption = None,
    ) -> None:
        """Measure each page's ink for `propose --blank-policy`; reports numbers, not content."""
        mode = _isolation(isolation)

        def action() -> dict:
            result = measure_ink(source, isolation=mode)
            write_new_json(output, result.model_dump(mode="json"))
            return {"ink": str(output), "pages": len(result.pages)}

        _json(_run(action))

    @app.command("propose")
    def propose_command(
        inputs: Annotated[list[Path], typer.Argument(help="Ordered source PDFs; read only.")],
        observations: Annotated[list[Path], typer.Option("--observations")],
        profile: Annotated[Path, typer.Option("--profile")],
        output: Annotated[Path, typer.Option("--output")],
        layout: Annotated[Path | None, typer.Option("--layout")] = None,
        boundary_policy: Annotated[Path | None, typer.Option("--boundary-policy")] = None,
        boundaries: Annotated[list[Path] | None, typer.Option("--boundaries")] = None,
        blank_policy: Annotated[Path | None, typer.Option("--blank-policy")] = None,
        ink: Annotated[list[Path] | None, typer.Option("--ink")] = None,
        isolation: IsolationOption = None,
    ) -> None:
        """Suggest document splits and upright rotations; compose separately to accept."""
        mode = _isolation(isolation)

        def action() -> dict:
            sets = []
            for path in observations:
                data = read_control_file(path, 8 * 1024 * 1024)
                if len(data) > 8 * 1024 * 1024:
                    raise CaptureError("Observation set exceeds 8 MiB.", code="SCHEMA_INVALID")
                try:
                    sets.append(ObservationSet.model_validate_json(data))
                except ValidationError:
                    # Never echo the rejected input: it can contain code payloads.
                    raise CaptureError(
                        "Invalid observation set (schema observation-set/1).", code="SCHEMA_INVALID"
                    ) from None
            policy = _load_boundary(boundary_policy, BoundaryPolicy) if boundary_policy else None
            boundary_sets = [_load_boundary(path, BoundarySet) for path in boundaries or ()]
            blanks = _load_boundary(blank_policy, BlankPolicy) if blank_policy else None
            ink_sets = [_load_boundary(path, InkSet) for path in ink or ()]
            result = propose(
                inputs,
                sets,
                load_profile(profile),
                boundary_policy=policy,
                boundary_sets=boundary_sets,
                blank_policy=blanks,
                ink_sets=ink_sets,
                isolation=mode,
            )
            # Preflight prevents an ordinary existing second target from leaving a partial pair.
            targets = [output] + ([layout] if layout and result.layout else [])
            message = "Proposal outputs must be distinct new files."
            if len({p.resolve() for p in targets}) != len(targets):
                raise CaptureError(message)
            if any(p.exists() or p.is_symlink() for p in targets):
                raise CaptureError(message, code="OUTPUT_EXISTS")
            with _stop_signals_deferred():
                write_new_json(output, result.model_dump(mode="json"))
                if layout is not None and result.layout is not None:
                    try:
                        write_new_json(layout, result.layout.model_dump(mode="json"))
                    except BaseException:
                        output.unlink()  # our own new file: never leave half a proposal pair
                        raise
            return {
                "proposal": str(output),
                "status": result.status,
                "review_items": len(result.review),
                "notice_items": len(result.notices),
                "layout": str(layout) if layout and result.layout else None,
            }

        summary = _run(action)
        _json(summary)
        if summary["status"] == "review_required":
            raise typer.Exit(3)
