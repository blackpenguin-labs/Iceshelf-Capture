"""Parse serialized plans (plan/1-5) without PDF work: bounded, discriminated, digest-checked."""

from collections.abc import Sequence
from typing import Annotated

from pydantic import Field, TypeAdapter, ValidationError

from iceshelf_capture.batch_planning import digest_batch_plan, validate_batch_plan
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.limits import MiB
from iceshelf_capture.models import Inventory, ProcessingPlan
from iceshelf_capture.models_batch import PlanV3, PlanV4, PlanV5
from iceshelf_capture.planning import digest_plan, ensure_consistent_inventory, validate_plan

MAX_PLAN_BYTES = 8 * MiB

AnyPlan = ProcessingPlan | PlanV3 | PlanV4 | PlanV5
_plan_adapter = TypeAdapter(Annotated[AnyPlan, Field(discriminator="schema_version")])


def parse_plan(data: bytes) -> AnyPlan:
    """Validate plan/1-5 JSON of at most 8 MiB structurally and verify its digest.

    This does not check the plan against any source. A caller that accepts a plan from a
    client must also call `check_plan` with the inventories published by the isolated
    worker. Errors carry fixed messages only: no plan content, no pydantic details.
    """
    if not isinstance(data, bytes | bytearray | memoryview):
        raise CaptureError("Plan must be given as bytes.")
    if memoryview(data).nbytes > MAX_PLAN_BYTES:
        raise CaptureError(
            f"Plan exceeds {MAX_PLAN_BYTES} bytes (8 MiB maximum).", code="PLAN_INVALID"
        )
    try:
        plan = _plan_adapter.validate_json(bytes(data))
    except ValidationError:
        raise CaptureError(
            "Invalid plan file (schema plan/1 to plan/5).", code="PLAN_INVALID"
        ) from None
    recomputed = (
        digest_batch_plan(plan) if isinstance(plan, PlanV3 | PlanV4 | PlanV5) else digest_plan(plan)
    )
    if recomputed != plan.plan_digest:
        raise CaptureError(
            "Plan digest mismatch. Create a new plan after editing it.", code="PLAN_INVALID"
        )
    return plan


def check_plan(plan: AnyPlan, inventories: Sequence[Inventory]) -> None:
    """Check a parsed plan against the inventories of its inputs, in plan order; PDF-free.

    The inventories must be the ones published by the isolated worker for the exact source
    bytes. Raises CaptureError for an inconsistent inventory, a wrong inventory count, a
    changed source snapshot, or any accounting error of the plan. plan/4 and plan/5 deskew
    angles and scales are not checked here: the isolated Apply re-checks them
    (`batch_execution.apply_batch_plan` runs `_deskew_check`).
    """
    for inventory in inventories:
        ensure_consistent_inventory(inventory)
    if isinstance(plan, PlanV3 | PlanV4 | PlanV5):
        validate_batch_plan(plan, inventories)
        return
    if len(inventories) != 1:
        raise CaptureError("plan/1 and plan/2 require exactly one inventory.", code="PLAN_STALE")
    validate_plan(plan, inventories[0])


def plan_source_hashes(plan: AnyPlan) -> tuple[str, ...]:
    """SHA-256 of each source the plan binds: one for plan/1-2, the inputs in order for plan/3-5."""
    if isinstance(plan, PlanV3 | PlanV4 | PlanV5):
        return tuple(item.source.sha256 for item in plan.inputs)
    return (plan.source.sha256,)
