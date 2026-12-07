"""Operator inventory of explicitly selected Capture storage roots."""

from pathlib import Path
from typing import Annotated

import typer

from iceshelf_capture.storage_inventory import storage_inventory
from iceshelf_capture.storage_walk import DEFAULT_ENTRY_LIMIT


def register(app: typer.Typer) -> None:
    from iceshelf_capture.cli import _json, _run

    @app.command("storage-inventory")
    def inventory_command(
        intake_store: Annotated[Path | None, typer.Option(help="Store used by ingest.")] = None,
        spool: Annotated[
            Path | None, typer.Option(help="Spool paired with the intake store.")
        ] = None,
        promotion_state: Annotated[
            list[Path] | None, typer.Option(help="Promote or eSCL state directory. Repeatable.")
        ] = None,
        run: Annotated[
            list[Path] | None, typer.Option(help="One Apply output directory. Repeatable.")
        ] = None,
        recognition_store: Annotated[
            list[Path] | None,
            typer.Option(help="Workspace passed to recognize --store. Repeatable."),
        ] = None,
        max_entries: Annotated[
            int, typer.Option(min=1, help="Directory entries to examine across all selected roots.")
        ] = DEFAULT_ENTRY_LIMIT,
    ) -> None:
        """Report aggregate storage measurements as JSON. Exit 3 for incomplete coverage."""
        result = _run(
            lambda: storage_inventory(
                intake_store=intake_store,
                spool_dir=spool,
                promotion_states=promotion_state or (),
                runs=run or (),
                recognition_stores=recognition_store or (),
                max_entries=max_entries,
            )
        )
        _json(result)
        if result["partial"]:
            raise typer.Exit(3)
