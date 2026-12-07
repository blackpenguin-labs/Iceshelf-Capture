"""Folder/spool intake commands: one reconciliation round, or a watch loop until a signal."""

import json
import signal
import threading
from pathlib import Path
from typing import Annotated

import typer

from iceshelf_capture.ingest import ingest_once
from iceshelf_capture.models_intake import IngestReport
from iceshelf_capture.watch import watch

SpoolArgument = Annotated[Path, typer.Argument(help="Spool directory to take deliveries from.")]
StoreOption = Annotated[
    Path, typer.Option("--store", help="Intake store; created (mode 0700) when missing.")
]
GroupReadOption = Annotated[
    bool,
    typer.Option(
        "--group-read",
        help="Make the store group-readable (dirs 0750, files 0640); the group is host-set.",
    ),
]
MinAgeOption = Annotated[
    float,
    typer.Option("--min-age", min=0.0, help="Seconds a file must be unchanged (settling hint)."),
]


def register(app: typer.Typer) -> None:
    from iceshelf_capture.cli import _json, _run

    @app.command("ingest")
    def ingest_command(
        spool: SpoolArgument,
        store: StoreOption,
        min_age: MinAgeOption = 5.0,
        group_read: GroupReadOption = False,
    ) -> None:
        """Secure complete deliveries of a spool into the store, then acknowledge them."""
        report = _run(lambda: ingest_once(spool, store, min_age=min_age, group_read=group_read))
        _json(report.model_dump(mode="json"))

    @app.command("watch")
    def watch_command(
        spool: SpoolArgument,
        store: StoreOption,
        interval: Annotated[
            float, typer.Option("--interval", min=0.1, help="Seconds between periodic rounds.")
        ] = 60.0,
        min_age: MinAgeOption = 5.0,
        group_read: GroupReadOption = False,
    ) -> None:
        """Run intake rounds until SIGINT or SIGTERM; the current round is finished first."""
        stop = threading.Event()
        previous = {
            number: signal.signal(number, lambda *_: stop.set())
            for number in (signal.SIGINT, signal.SIGTERM)
        }
        blocked: list[dict] = []

        def on_report(report: IngestReport) -> None:
            nonlocal blocked
            value = report.model_dump(mode="json")
            # One line per round that changed something; a new blocked set counts as a change.
            if value["secured"] or value["acknowledged"] or value["blocked"] != blocked:
                typer.echo(json.dumps(value, ensure_ascii=False, allow_nan=False))
            blocked = value["blocked"]

        try:
            _run(
                lambda: watch(
                    spool,
                    store,
                    interval=interval,
                    min_age=min_age,
                    stop=stop,
                    on_report=on_report,
                    group_read=group_read,
                )
            )
        finally:
            for number, handler in previous.items():
                signal.signal(number, handler)
