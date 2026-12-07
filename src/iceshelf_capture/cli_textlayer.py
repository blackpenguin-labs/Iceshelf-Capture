"""Explicit textlayer plan/apply CLI; ordinary apply remains unchanged."""

from collections import Counter
from pathlib import Path
from typing import Annotated

import typer
from pydantic import Field, TypeAdapter

from iceshelf_capture.artifact_store import _read
from iceshelf_capture.models_recognition import load_profile
from iceshelf_capture.models_textlayer import TextLayerPlan, TextLayerPlanV4
from iceshelf_capture.publication import write_new_json
from iceshelf_capture.status import MAX_JSON_BYTES
from iceshelf_capture.textlayer_execution import apply_textlayer_plan
from iceshelf_capture.textlayer_planning import create_textlayer_plan

_layer_plans = TypeAdapter(
    Annotated[TextLayerPlan | TextLayerPlanV4, Field(discriminator="schema_version")]
)


def summary(outputs):
    return dict(Counter(f"{p.decision}:{p.reason}" for o in outputs for p in o.pages))


def register(app: typer.Typer):
    from iceshelf_capture.cli import IsolationOption, _isolation, _json, _plan_file, _run

    textlayer = typer.Typer(
        no_args_is_help=True, help="Plan and publish invisible searchable derivatives."
    )
    app.add_typer(textlayer, name="textlayer")

    @textlayer.command("plan")
    def plan_command(
        run_dir: Path,
        observations: Annotated[list[Path], typer.Option("--observations")],
        profiles: Annotated[
            list[Path],
            typer.Option(
                "--profile", help="Producing recognition profile; repeat for multiple profiles."
            ),
        ],
        output: Annotated[Path, typer.Option("--output")],
        isolation: IsolationOption = None,
    ):
        def action():
            plan = create_textlayer_plan(
                run_dir,
                observations,
                profiles=tuple(load_profile(path) for path in profiles),
                isolation=_isolation(isolation),
            )
            write_new_json(output, plan.model_dump(mode="json"))
            return plan

        plan = _run(action)
        _json({"plan_digest": plan.plan_digest, "pages": summary(plan.outputs)})

    @textlayer.command("apply")
    def apply_command(
        plan_file: Path,
        run_dir: Annotated[Path, typer.Option("--run")],
        observations: Annotated[list[Path], typer.Option("--observations")],
        output_dir: Annotated[Path, typer.Option("--output-dir")],
        resume: Annotated[bool, typer.Option("--resume")] = False,
        isolation: IsolationOption = None,
    ):
        def action():
            data = _read(plan_file, MAX_JSON_BYTES, too_large="PLAN_INVALID")
            plan = _plan_file(lambda: _layer_plans.validate_json(data))
            return apply_textlayer_plan(
                plan,
                run_dir,
                observations,
                output_dir,
                isolation=_isolation(isolation),
                resume=resume,
            )

        manifest = _run(action)
        _json(
            {
                "plan_digest": manifest.plan_digest,
                "output_files": [
                    r.output.derivative_file for r in manifest.outputs if r.output.derivative_file
                ],
                "pages": summary(r.output for r in manifest.outputs),
            }
        )
