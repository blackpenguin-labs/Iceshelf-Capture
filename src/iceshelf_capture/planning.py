"""Create and validate versioned plans bound to a source snapshot."""

from pathlib import Path

from pydantic import ValidationError

from iceshelf_capture import limits
from iceshelf_capture.annotation_planning import plan_annotations
from iceshelf_capture.errors import mark
from iceshelf_capture.feature_policy import check_features
from iceshelf_capture.form_planning import plan_form
from iceshelf_capture.limits import IsolationMode
from iceshelf_capture.models import (
    ExcludePage,
    Inventory,
    PageMapping,
    Plan,
    PlanV2,
    ProcessingPlan,
    RotatePage,
    plan_adapter,
)
from iceshelf_capture.pdf_io import CaptureError, _snapshot
from iceshelf_capture.publication import canonical_json, sha256
from iceshelf_capture.worker_runner import inventory_snapshot_result


def _mapping(page_ids: tuple[str, ...]) -> tuple[PageMapping, ...]:
    return tuple(
        PageMapping(
            occurrence_id=f"output-1:page:{number}",
            output_page_number=number,
            source_page_id=page_id,
        )
        for number, page_id in enumerate(page_ids, 1)
    )


def ensure_consistent_inventory(inventory: Inventory) -> None:
    """Reject an inventory whose pages do not match its source: count or numbers 1..n in order."""
    if len(inventory.pages) != inventory.source.page_count or any(
        page.page_number != number for number, page in enumerate(inventory.pages, 1)
    ):
        raise CaptureError("Inventory is inconsistent: pages must be numbered 1..page_count.")


def digest_plan(plan: ProcessingPlan) -> str:
    return sha256(canonical_json(plan.model_dump(mode="json", exclude={"plan_digest"})))


def create_plan(
    path: Path,
    rotations: tuple[tuple[int, int], ...] = (),
    *,
    order: tuple[int, ...] | None = None,
    exclusions: tuple[tuple[int, str], ...] | None = None,
    isolation: IsolationMode | None = None,
) -> ProcessingPlan:
    mode = limits.DEFAULT_MODE if isolation is None else isolation
    result = inventory_snapshot_result(_snapshot(path), mode=mode)
    plan = plan_from_inventory(result.inventory, rotations, order=order, exclusions=exclusions)
    check_features(result.features, rewrite_only=plan.schema_version == "plan/1")
    if plan.schema_version != "plan/1":
        numbers = {page.page_id: page.page_number for page in result.inventory.pages}
        mapping = tuple((0, numbers[m.source_page_id]) for m in plan.output_mapping)
        plan_annotations([result], mapping)
        plan_form([result.form], mapping)
    return plan


def plan_from_inventory(
    inventory: Inventory,
    rotations: tuple[tuple[int, int], ...] = (),
    *,
    order: tuple[int, ...] | None = None,
    exclusions: tuple[tuple[int, str], ...] | None = None,
) -> ProcessingPlan:
    """Build a plan/1 or plan/2 from an existing inventory without any PDF work.

    The inventory must be the one published by the isolated worker for the exact source
    bytes; only its internal consistency is checked here.
    """
    ensure_consistent_inventory(inventory)

    def page_id(number: int) -> str:
        if (
            isinstance(number, bool)
            or not isinstance(number, int)
            or not 1 <= number <= len(inventory.pages)
        ):
            raise CaptureError(f"Page {number} does not exist (page numbers start at 1).")
        return inventory.pages[number - 1].page_id

    operations = []
    seen = set()
    for page_number, delta in rotations:
        target = page_id(page_number)
        if isinstance(delta, bool) or delta not in (90, 180, 270):
            raise CaptureError("Rotation must be 90, 180 or 270 degrees clockwise.")
        if page_number in seen:
            raise CaptureError(f"Page {page_number} has more than one rotation operation.")
        seen.add(page_number)
        operations.append(RotatePage(source_page_id=target, delta_clockwise=delta))
    all_ids = tuple(page.page_id for page in inventory.pages)
    if order is None and exclusions is None:
        if not operations:
            raise CaptureError("A plan requires at least one explicit rotation.")
        plan: ProcessingPlan = Plan(
            source=inventory.source,
            operations=tuple(operations),
            output_mapping=_mapping(all_ids),
            plan_digest="0" * 64,
        )
    else:
        excluded = tuple(
            ExcludePage(source_page_id=page_id(number), reason=reason)
            for number, reason in exclusions or ()
        )
        excluded_ids = {item.source_page_id for item in excluded}
        output_ids = (
            tuple(page_id(number) for number in order)
            if order is not None
            else tuple(target for target in all_ids if target not in excluded_ids)
        )
        plan = PlanV2(
            source=inventory.source,
            output_mapping=_mapping(output_ids),
            exclusions=excluded,
            rotations=tuple(operations),
            plan_digest="0" * 64,
        )
    plan = type(plan).model_validate({**plan.model_dump(), "plan_digest": digest_plan(plan)})
    validate_plan(plan, inventory)
    return plan


def validate_plan(plan: ProcessingPlan, inventory: Inventory) -> dict[str, int]:
    # Revalidate caller-supplied models as well as JSON-loaded plans.
    try:
        plan = plan_adapter.validate_json(plan.model_dump_json())
    except ValidationError as error:
        mark(error, "PLAN_INVALID")
        raise
    if digest_plan(plan) != plan.plan_digest:
        raise CaptureError(
            "Plan digest mismatch. Create a new plan after editing operations.", code="PLAN_INVALID"
        )
    if plan.source != inventory.source:
        raise CaptureError("Input differs from the plan's source snapshot.", code="PLAN_STALE")
    page_ids = {page.page_id for page in inventory.pages}
    if isinstance(plan, Plan):
        if plan.output_mapping != _mapping(tuple(page.page_id for page in inventory.pages)):
            raise CaptureError(
                "Output mapping must preserve every source page exactly once, in order.",
                code="PLAN_INVALID",
            )
        operations = plan.operations
    else:
        output_ids = tuple(item.source_page_id for item in plan.output_mapping)
        if plan.output_mapping != _mapping(output_ids):
            raise CaptureError(
                "Output mapping must have contiguous page numbers and occurrence IDs.",
                code="PLAN_INVALID",
            )
        accounted = output_ids + tuple(item.source_page_id for item in plan.exclusions)
        if any(target not in page_ids for target in accounted):
            raise CaptureError("Plan references an unknown source page.", code="PLAN_INVALID")
        if len(accounted) != len(set(accounted)):
            raise CaptureError(
                "Each source page must appear exactly once; duplicate or contradictory assignment.",
                code="PLAN_INVALID",
            )
        if set(accounted) != page_ids:
            raise CaptureError(
                "Every source page must appear in the output or have an explicit exclusion.",
                code="PLAN_INVALID",
            )
        operations = plan.rotations
    output_ids = {item.source_page_id for item in plan.output_mapping}
    rotations = {}
    for operation in operations:
        if operation.source_page_id not in page_ids:
            raise CaptureError("Plan references an unknown source page.", code="PLAN_INVALID")
        if operation.source_page_id not in output_ids:
            raise CaptureError(
                "Rotation targets must be output pages, not excluded pages.", code="PLAN_INVALID"
            )
        if operation.source_page_id in rotations:
            raise CaptureError(
                "A source page may have only one rotation operation in this slice.",
                code="PLAN_INVALID",
            )
        rotations[operation.source_page_id] = operation.delta_clockwise
    return rotations
