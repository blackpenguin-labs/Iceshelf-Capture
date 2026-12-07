"""Validate plan/3 to plan/5: accounting, copies, deskew angles and scales, batch limits."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Annotated

from pydantic import Field, TypeAdapter, ValidationError

from iceshelf_capture.errors import CaptureError, mark
from iceshelf_capture.models import Inventory, SourcePage
from iceshelf_capture.models_batch import Occurrence, PlanV3, PlanV4, PlanV5
from iceshelf_capture.publication import canonical_json, sha256

MAX_INPUTS = 32
MAX_TOTAL_INPUT_BYTES = 256 * 1024 * 1024
MAX_PLAN_PAGES = 5000
MAX_OUTPUTS = 100


def page_instance_id(input_number: int, page_number: int) -> str:
    return f"input-{input_number}:page:{page_number}"


def digest_batch_plan(plan: PlanV3 | PlanV4 | PlanV5) -> str:
    return sha256(canonical_json(plan.model_dump(mode="json", exclude={"plan_digest"})))


@dataclass(frozen=True)
class ResolvedOccurrence:
    occurrence: Occurrence
    input_index: int  # 0-based position in plan.inputs and in the Apply input list
    source: SourcePage
    rotation_after: int
    deskew_degrees: float = 0.0  # plan/4 and later; 0 means no deskew
    deskew_scale: float = 1.0  # plan/5 only; 1 means pure rotation


batch_plan_adapter = TypeAdapter(
    Annotated[PlanV3 | PlanV4 | PlanV5, Field(discriminator="schema_version")]
)


def check_batch_limits(inventories: Sequence[Inventory]) -> None:
    if not 1 <= len(inventories) <= MAX_INPUTS:
        raise CaptureError(f"A batch needs between 1 and {MAX_INPUTS} input PDFs.")
    if sum(item.source.size_bytes for item in inventories) > MAX_TOTAL_INPUT_BYTES:
        raise CaptureError("Batch inputs exceed 268435456 bytes (256 MiB) in total.")
    if sum(item.source.page_count for item in inventories) > MAX_PLAN_PAGES:
        raise CaptureError(f"Batch inputs exceed {MAX_PLAN_PAGES} pages in total.")


def validate_batch_plan(
    plan: PlanV3 | PlanV4 | PlanV5, inventories: Sequence[Inventory]
) -> tuple[tuple[ResolvedOccurrence, ...], ...]:
    """Check a plan/3, plan/4 or plan/5 against the inventories of the given inputs, in order.

    Returns the resolved occurrences per output. Raises CaptureError for a stale digest, a
    changed or reordered input, malformed IDs, missing or double accounting, an unmarked
    duplicate use, a copy marker on a first use, or exceeded batch limits.
    """
    try:
        plan = batch_plan_adapter.validate_json(plan.model_dump_json())
    except ValidationError as error:
        mark(error, "PLAN_INVALID")
        raise
    if digest_batch_plan(plan) != plan.plan_digest:
        raise CaptureError(
            "Plan digest mismatch. Create a new plan after editing it.", code="PLAN_INVALID"
        )
    check_batch_limits(inventories)
    if len(plan.outputs) > MAX_OUTPUTS:
        raise CaptureError(
            f"A plan may produce at most {MAX_OUTPUTS} outputs.", code="PLAN_INVALID"
        )
    if len(plan.inputs) != len(inventories):
        raise CaptureError("The number of inputs differs from the plan.", code="PLAN_STALE")
    for number, (declared, inventory) in enumerate(zip(plan.inputs, inventories, strict=True), 1):
        if declared.input_id != f"input-{number}":
            raise CaptureError(
                "Plan inputs must be numbered input-1, input-2, ... in order.", code="PLAN_INVALID"
            )
        if declared.source != inventory.source:
            raise CaptureError(
                f"Input {number} differs from the plan's source snapshot.",
                code="PLAN_STALE",
                context={"input": number},
            )
    pages = {
        page_instance_id(number, page.page_number): (number - 1, page)
        for number, inventory in enumerate(inventories, 1)
        for page in inventory.pages
    }
    uses: dict[str, int] = {}
    resolved_outputs = []
    total = 0
    for output_number, output in enumerate(plan.outputs, 1):
        if output.output_id != f"output-{output_number}" or output.file_name != (
            f"result-{output_number}.pdf"
        ):
            raise CaptureError(
                "Outputs must be numbered output-1, output-2, ... in order.", code="PLAN_INVALID"
            )
        resolved = []
        for page_number, occurrence in enumerate(output.pages, 1):
            if (
                occurrence.output_page_number != page_number
                or occurrence.occurrence_id != f"output-{output_number}:page:{page_number}"
            ):
                raise CaptureError(
                    "Output pages must have contiguous numbers and occurrence IDs.",
                    code="PLAN_INVALID",
                )
            if occurrence.source_page_id not in pages:
                raise CaptureError(
                    "Plan references an unknown source page instance.", code="PLAN_INVALID"
                )
            first_use = occurrence.source_page_id not in uses
            if occurrence.is_copy == first_use:
                raise CaptureError(
                    "Only the second and later uses of a page instance must be marked as copy.",
                    code="PLAN_INVALID",
                )
            uses[occurrence.source_page_id] = uses.get(occurrence.source_page_id, 0) + 1
            input_index, source = pages[occurrence.source_page_id]
            after = (source.rotation_clockwise + occurrence.delta_clockwise) % 360
            resolved.append(
                ResolvedOccurrence(
                    occurrence,
                    input_index,
                    source,
                    after,
                    getattr(occurrence, "deskew_degrees", 0.0),
                    getattr(occurrence, "deskew_scale", 1.0),
                )
            )
        total += len(resolved)
        resolved_outputs.append(tuple(resolved))
    if total > MAX_PLAN_PAGES:
        raise CaptureError(
            f"A plan may produce at most {MAX_PLAN_PAGES} output pages.", code="PLAN_INVALID"
        )
    excluded = [item.source_page_id for item in plan.exclusions]
    if any(target not in pages for target in excluded):
        raise CaptureError("Plan references an unknown source page instance.", code="PLAN_INVALID")
    if len(excluded) != len(set(excluded)) or set(excluded) & uses.keys():
        raise CaptureError(
            "A page instance is excluded twice or both used and excluded.", code="PLAN_INVALID"
        )
    if set(excluded) | uses.keys() != pages.keys():
        raise CaptureError(
            "Every source page instance must be used or have an explicit exclusion.",
            code="PLAN_INVALID",
        )
    return tuple(resolved_outputs)
