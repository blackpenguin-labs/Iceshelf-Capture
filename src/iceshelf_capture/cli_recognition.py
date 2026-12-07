"""CLI adapter for recognition: observations only, never document changes."""

from pathlib import Path
from typing import Annotated

import typer

from iceshelf_capture.models_recognition import load_profile
from iceshelf_capture.publication import write_new_json
from iceshelf_capture.recognition import recognize_pdf


def register(app: typer.Typer) -> None:
    from iceshelf_capture.cli import IsolationOption, _isolation, _json, _run

    @app.command("recognize")
    def recognize_command(
        input_path: Annotated[Path, typer.Argument(help="Source PDF; read only.")],
        profile_path: Annotated[
            Path, typer.Option("--profile", help="recognition-profile/1 JSON.")
        ],
        output: Annotated[
            Path, typer.Option("--output", help="New observation-set/1 JSON; never replaced.")
        ],
        store: Annotated[
            Path | None,
            typer.Option("--store", help="Reuse completed per-page OCR artifacts in DIR."),
        ] = None,
        isolation: IsolationOption = None,
    ) -> None:
        """Record codes, zones, OCR and geometry; OCR is not guaranteed verbatim."""
        mode = _isolation(isolation)

        def action() -> dict[str, object]:
            profile = load_profile(profile_path)
            result = recognize_pdf(input_path, profile, isolation=mode, store=store)
            write_new_json(output, result.model_dump(mode="json"))
            kinds: dict[str, int] = {}
            for item in result.observations:
                kinds[item.kind] = kinds.get(item.kind, 0) + 1
            return {
                "observation_set": str(output),
                "source_sha256": result.source_sha256,
                "pages": len(result.pages),
                "observations": kinds,
                "review_needed": sum(bool(item.review) for item in result.observations),
                "complete": sum(
                    item.text_source is not None and item.text_source.status == "complete"
                    for item in result.observations
                ),
                "incomplete": sum(
                    item.text_source is not None and item.text_source.status == "incomplete"
                    for item in result.observations
                ),
                "not_required": sum(
                    item.text_source is not None and item.text_source.status == "not_required"
                    for item in result.observations
                ),
            }

        _json(_run(action))
