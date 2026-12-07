"""Typer adapter for ordered multi-input layout composition."""

from pathlib import Path
from typing import Annotated

import typer

from iceshelf_capture.batch_compose import create_batch_plan, load_layout
from iceshelf_capture.models_batch import PlanV3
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
    ) -> None:
        mode = _isolation(isolation)

        def action() -> PlanV3:
            plan = create_batch_plan(inputs, load_layout(layout), isolation=mode)
            write_new_json(output, plan.model_dump(mode="json"))
            return plan

        plan = _run(action)
        _json({"plan_file": str(output), "plan_digest": plan.plan_digest})
