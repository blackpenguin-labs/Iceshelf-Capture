"""Scanner staging promoter command adapter."""

import json
import signal
import threading
from pathlib import Path
from typing import Annotated

import typer

from iceshelf_capture.models_promote import PromoteReport
from iceshelf_capture.promote import promote


def register(app: typer.Typer) -> None:
    from iceshelf_capture.cli import IsolationOption, _isolation, _run

    @app.command("promote")
    def promote_command(
        staging: Annotated[Path, typer.Argument(help="Scanner staging directory.")],
        spool: Annotated[Path, typer.Argument(help="Intake spool directory.")],
        state: Annotated[Path, typer.Option("--state", help="Existing promoter state directory.")],
        quiet: Annotated[float, typer.Option("--quiet", min=0.0)] = 30.0,
        interval: Annotated[float, typer.Option("--interval", min=0.1)] = 60.0,
        once: Annotated[bool, typer.Option("--once")] = False,
        max_consecutive_failures: Annotated[
            int,
            typer.Option(
                "--max-consecutive-failures",
                min=1,
                help="Stop after this many consecutive inspection failures.",
            ),
        ] = 3,
        check: Annotated[
            bool, typer.Option("--check", help="Check startup and real mount renames, then exit.")
        ] = False,
        isolation: IsolationOption = None,
    ) -> None:
        """Promote observed, closed, quiet and inspected scans using no-replace renames."""
        if check:
            from iceshelf_capture.promote_check import check as check_layout

            result = check_layout(staging, spool, state)
            typer.echo(json.dumps(result, allow_nan=False))
            raise typer.Exit(0 if result["ok"] else 1)
        mode = _isolation(isolation)
        stop = threading.Event()
        previous = {
            number: signal.signal(number, lambda *_: stop.set())
            for number in (signal.SIGINT, signal.SIGTERM)
        }

        def report(value: PromoteReport) -> None:
            if value.promoted or value.quarantined:
                typer.echo(
                    json.dumps(value.model_dump(mode="json"), ensure_ascii=False, allow_nan=False)
                )

        try:
            _run(
                lambda: promote(
                    staging,
                    spool,
                    state,
                    quiet=quiet,
                    interval=interval,
                    once=once,
                    stop=stop,
                    on_report=report,
                    mode=mode,
                    max_consecutive_failures=max_consecutive_failures,
                )
            )
        finally:
            for number, handler in previous.items():
                signal.signal(number, handler)
