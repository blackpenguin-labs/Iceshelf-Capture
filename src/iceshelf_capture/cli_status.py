"""Read-only CLI status adapter (exit 0 complete, 3 resumable, 4 blocked, 1 error)."""

from pathlib import Path
from typing import Annotated

import typer

from iceshelf_capture.status import RunStatus, run_status


def register(app: typer.Typer) -> None:
    from iceshelf_capture.cli import _json

    @app.command("status")
    def status_command(
        output_dir: Annotated[
            Path, typer.Argument(help="Run directory to inspect without writes.")
        ],
        as_json: Annotated[bool, typer.Option("--json", help="Emit status/1 JSON.")] = False,
    ) -> None:
        """Inspect a run. Exit: 0 complete, 3 resumable, 4 blocked, 1 error."""
        try:
            result = run_status(output_dir)
        except OSError:
            result = RunStatus(state="blocked", reason="io_error")
        if as_json:
            _json(result.model_dump(mode="json"))
        else:
            missing = "unknown" if result.missing is None else str(len(result.missing))
            typer.echo(
                f"{result.state}: {result.reason or 'verified'}; "
                f"published={len(result.published)}, staged-only={len(result.staged_only)}, "
                f"missing={missing}, artifact-index={result.artifact_index_entries}, "
                f"artifact-missing={result.artifact_missing_count}"
            )
        raise typer.Exit({"complete": 0, "resumable": 3, "blocked": 4}[result.state])
