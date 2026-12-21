"""Typer adapter for ordered multi-input layout composition."""

from pathlib import Path
from typing import Annotated

import typer

from iceshelf_capture import deskew
from iceshelf_capture.batch_compose import create_batch_plan, load_layout
from iceshelf_capture.models_batch import BatchPlan
from iceshelf_capture.publication import write_new_json


def register(plan_app: typer.Typer) -> None:
    """Attach compose without coupling the application layer to the CLI."""
    # Defer imports so this module can also be imported before cli.
    from iceshelf_capture.cli import IsolationOption, _isolation, _json, _run

    @plan_app.command("compose")
    def compose_command(
        inputs: Annotated[
            list[Path], typer.Option("--input", help="Source PDF; repeat in input order.")
        ],
        layout: Annotated[
            Path, typer.Option("--layout", help="Human-authored layout/1 or layout/2 JSON.")
        ],
        output: Annotated[Path, typer.Option("--output", help="New plan JSON; never overwritten.")],
        isolation: IsolationOption = None,
        min_fit_scale: Annotated[
            float,
            typer.Option(
                "--min-fit-scale",
                help="Deskew floor (0.90 to 1, up to four decimals). Use 1 for rotation only.",
            ),
        ] = deskew.DEFAULT_MIN_FIT_SCALE,
    ) -> None:
        mode = _isolation(isolation)

        def action() -> BatchPlan:
            plan = create_batch_plan(
                inputs, load_layout(layout), isolation=mode, min_fit_scale=min_fit_scale
            )
            write_new_json(output, plan.model_dump(mode="json"))
            return plan

        plan = _run(action)
        _json({"plan_file": str(output), "plan_digest": plan.plan_digest})
