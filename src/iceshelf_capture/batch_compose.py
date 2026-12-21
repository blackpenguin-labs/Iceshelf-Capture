"""Translate bounded human-authored layouts into hash-bound batch plans."""

from collections.abc import Sequence
from pathlib import Path
from typing import Annotated

from pydantic import Field, TypeAdapter, ValidationError

from iceshelf_capture import batch_planning, deskew, limits
from iceshelf_capture.annotation_planning import plan_batch_annotations
from iceshelf_capture.batch_planning import (
    MAX_TOTAL_INPUT_BYTES,
    check_batch_limits,
    digest_batch_plan,
    page_instance_id,
    validate_batch_plan,
)
from iceshelf_capture.control_files import read_control_file
from iceshelf_capture.errors import (
    CaptureError,
    DeskewRejectedError,
    IsolationError,
    RejectedDeskew,
)
from iceshelf_capture.feature_policy import check_features
from iceshelf_capture.form_planning import plan_batch_forms
from iceshelf_capture.limits import IsolationMode
from iceshelf_capture.models import Inventory
from iceshelf_capture.models_batch import (
    V5_MIN_FIT_SCALE,
    BatchPlan,
    ExcludeInstance,
    InputDocument,
    Layout,
    LayoutV2,
    Occurrence,
    OccurrenceV4,
    OutputDocument,
    OutputDocumentV4,
    PlanV3,
    PlanV4,
)
from iceshelf_capture.pdf_io import _snapshot
from iceshelf_capture.planning import ensure_consistent_inventory
from iceshelf_capture.worker_protocol import DeskewBatchResult, WorkerRequest
from iceshelf_capture.worker_runner import inventory_snapshot_result, run_worker, staged_batch_job

MAX_LAYOUT_BYTES = 1024 * 1024
layout_adapter = TypeAdapter(Annotated[Layout | LayoutV2, Field(discriminator="schema_version")])


def parse_layout(data: bytes) -> Layout | LayoutV2:
    """Validate at most 1 MiB of layout/1 or layout/2 JSON against its strict schema."""
    if not isinstance(data, bytes | bytearray | memoryview):
        raise CaptureError("Layout must be given as bytes.")
    if memoryview(data).nbytes > MAX_LAYOUT_BYTES:
        raise CaptureError("Layout exceeds 1048576 bytes (1 MiB maximum).", code="SCHEMA_INVALID")
    try:
        return layout_adapter.validate_json(bytes(data))
    except ValidationError:
        raise CaptureError(
            "Invalid layout file (schema layout/1 or layout/2).", code="SCHEMA_INVALID"
        ) from None


def load_layout(path: Path) -> Layout | LayoutV2:
    """Read at most 1 MiB of layout/1 or layout/2 JSON and validate its strict schema."""
    return parse_layout(read_control_file(path, MAX_LAYOUT_BYTES))


def _parse_reference(reference: str) -> tuple[str, int, float, bool]:
    """Split a layout/2 page reference into source, rotation, deskew degrees, copy."""
    is_copy = reference.endswith("+copy")
    reference = reference.removesuffix("+copy")
    source_part, separator, degrees_text = reference.partition("~")
    source, _, rotation = source_part.partition("@")
    degrees = float(degrees_text) if separator else 0.0
    return source, int(rotation) if rotation else 0, degrees, is_copy


def _reject_deskew(results: DeskewBatchResult, layout: LayoutV2) -> None:
    """Raise one DeskewRejectedError listing every rejected page by reference and reason."""
    positions = {
        f"output-{j}:page:{n}": (j, n, reference)
        for j, output in enumerate(layout.outputs, 1)
        for n, reference in enumerate(output.pages, 1)
    }
    rejected = tuple(page for page in results.pages if not page.accepted)
    if not rejected:
        return
    listed = tuple(
        RejectedDeskew(
            reference=positions[page.occurrence_id][2],
            output_index=positions[page.occurrence_id][0],
            page_index=positions[page.occurrence_id][1],
            reason=page.reason,
        )
        for page in rejected
    )
    first = rejected[0]
    reason = deskew.rejection_reason(first.reason, first.degrees, first.scale, first.margin_pt)
    message = f"Layout deskew for {listed[0].reference} rejected: {reason}."
    if len(listed) > 1:
        message += f" {len(listed) - 1} more page(s) were rejected too."
    raise DeskewRejectedError(message, listed)


def _fitted_plan(plan: PlanV4, results: DeskewBatchResult, inventories) -> BatchPlan:
    """Use the earliest schema that can represent every fitted occurrence."""
    scales = {page.occurrence_id: page.scale for page in results.pages if page.scale != 1.0}
    if not scales:
        return plan
    data = plan.model_dump()
    data["schema_version"] = "plan/6" if min(scales.values()) < V5_MIN_FIT_SCALE else "plan/5"
    for output in data["outputs"]:
        for occurrence in output["pages"]:
            occurrence["deskew_scale"] = scales.get(occurrence["occurrence_id"], 1.0)
    interim = batch_planning.batch_plan_adapter.validate_python(data)
    fitted = batch_planning.batch_plan_adapter.validate_python(
        {**data, "plan_digest": digest_batch_plan(interim)}
    )
    validate_batch_plan(fitted, inventories)
    return fitted


def _plan_from_inventories(
    inventories: Sequence[Inventory], layout: Layout | LayoutV2
) -> PlanV3 | PlanV4:
    """Translate a layout into a validated plan/3 (layout/1) or plan/4 (layout/2); PDF-free."""
    check_batch_limits(inventories)

    def resolve(reference: str) -> str:
        input_number, page_number = map(int, reference.split(":"))
        if not 1 <= input_number <= len(inventories):
            raise CaptureError(
                f"Layout reference {reference!r}: input {input_number} does not exist "
                f"(batch has {len(inventories)} inputs)."
            )
        page_count = inventories[input_number - 1].source.page_count
        if not 1 <= page_number <= page_count:
            raise CaptureError(
                f"Layout reference {reference!r}: page {page_number} does not exist "
                f"in input {input_number} (has {page_count} pages)."
            )
        return page_instance_id(input_number, page_number)

    versioned = isinstance(layout, LayoutV2)
    inputs = tuple(
        InputDocument(input_id=f"input-{number}", source=inventory.source)
        for number, inventory in enumerate(inventories, 1)
    )
    exclusions = tuple(
        ExcludeInstance(source_page_id=resolve(item.page), reason=item.reason)
        for item in layout.exclusions
    )
    outputs = []
    for output_number, output in enumerate(layout.outputs, 1):
        occurrences = []
        for number, reference in enumerate(output.pages, 1):
            source, rotation, degrees, is_copy = _parse_reference(reference)
            occurrences.append(
                OccurrenceV4(
                    occurrence_id=f"output-{output_number}:page:{number}",
                    output_page_number=number,
                    source_page_id=resolve(source),
                    delta_clockwise=rotation,
                    is_copy=is_copy,
                    deskew_degrees=degrees,
                )
                if versioned
                else Occurrence(
                    occurrence_id=f"output-{output_number}:page:{number}",
                    output_page_number=number,
                    source_page_id=resolve(source),
                    delta_clockwise=rotation,
                    is_copy=is_copy,
                )
            )
        outputs.append(
            OutputDocumentV4(
                output_id=f"output-{output_number}",
                file_name=f"result-{output_number}.pdf",
                pages=tuple(occurrences),
            )
            if versioned
            else OutputDocument(
                output_id=f"output-{output_number}",
                file_name=f"result-{output_number}.pdf",
                pages=tuple(occurrences),
            )
        )
    plan = (
        PlanV4(inputs=inputs, outputs=tuple(outputs), exclusions=exclusions, plan_digest="0" * 64)
        if versioned
        else PlanV3(
            inputs=inputs, outputs=tuple(outputs), exclusions=exclusions, plan_digest="0" * 64
        )
    )
    plan = batch_planning.batch_plan_adapter.validate_python(
        {**plan.model_dump(), "plan_digest": digest_batch_plan(plan)}
    )
    validate_batch_plan(plan, inventories)
    return plan


def batch_plan_from_inventories(inventories: Sequence[Inventory], layout: Layout) -> PlanV3:
    """Build a plan/3 from published inventories of ordered inputs without any PDF work.

    A layout/2 (plan/4) is rejected: its deskew angles need the isolated deskew check on the
    exact input bytes before a plan may exist, so it stays bound to `create_batch_plan`.
    The inventories must be the ones published by the isolated worker for the exact source
    bytes, in input order; only their internal consistency is checked here.
    """
    if isinstance(layout, LayoutV2):
        raise CaptureError(
            "layout/2 (deskew) needs the isolated deskew check; "
            "only layout/1 can be planned from inventories."
        )
    for inventory in inventories:
        ensure_consistent_inventory(inventory)
    plan = _plan_from_inventories(inventories, layout)
    if isinstance(plan, PlanV4):
        raise CaptureError("Unexpected plan schema for layout/1.")
    return plan


def create_batch_plan(
    paths: Sequence[Path],
    layout: Layout | LayoutV2,
    *,
    isolation: IsolationMode | None = None,
    min_fit_scale: float = deskew.DEFAULT_MIN_FIT_SCALE,
) -> BatchPlan:
    """Inventory ordered inputs in isolated workers and account for every page instance.

    A layout/1 becomes a plan/3 unchanged; a layout/2 becomes a plan/4. When the plan
    deskews any page, an isolated worker validates it (page class, balanced program,
    truncation) before the plan is returned. A page whose rotated foreground would leave
    the CropBox is fitted: the worker computes the largest scale in
    ``[min_fit_scale, 1]`` that keeps it inside. The floor defaults to 0.95 and accepts
    [0.90, 1] at four decimals. A fitted plan carries every scale in plan/5, or plan/6
    if any scale is below 0.98. Without any fitted page the plan stays a
    byte-identical plan/4. All rejected pages are reported at once in a
    ``DeskewRejectedError``.
    """
    if not deskew.valid_scale(min_fit_scale):
        raise CaptureError("min_fit_scale must be in [0.90, 1] with at most four decimals.")
    # Check count before reading any source, bytes before parsing the next snapshot,
    # and pages immediately after each inventory (not only at the end of the batch).
    if not 1 <= len(paths) <= batch_planning.MAX_INPUTS:
        raise CaptureError(f"A batch needs between 1 and {batch_planning.MAX_INPUTS} input PDFs.")
    mode = limits.DEFAULT_MODE if isolation is None else isolation
    inventories, forms, results = [], [], []
    snapshots = [] if isinstance(layout, LayoutV2) else None
    total_bytes = 0
    for path in paths:
        data = _snapshot(path)
        if snapshots is not None:
            snapshots.append(data)
        total_bytes += len(data)
        if total_bytes > MAX_TOTAL_INPUT_BYTES:
            raise CaptureError("Batch inputs exceed 268435456 bytes (256 MiB) in total.")
        result = inventory_snapshot_result(data, mode=mode, limits=limits.DEFAULT_LIMITS)
        check_features(result.features, rewrite_only=False)
        inventories.append(result.inventory)
        forms.append(result.form)
        results.append(result)
        check_batch_limits(inventories)

    plan = _plan_from_inventories(inventories, layout)
    resolved = validate_batch_plan(plan, inventories)
    plan_batch_annotations(results, resolved)
    plan_batch_forms(resolved, forms)
    if (
        isinstance(plan, PlanV4)
        and snapshots is not None
        and any(occurrence.deskew_degrees for output in plan.outputs for occurrence in output.pages)
    ):
        with staged_batch_job(tuple(snapshots), 0) as (sources, _):
            response = run_worker(
                WorkerRequest(
                    operation="deskew_check",
                    input_path=str(sources[0]),
                    input_paths=tuple(map(str, sources)),
                    batch_plan=plan,
                    expected_inventories=tuple(inventories),
                    mode=mode,
                    fit_scale=True,
                    min_fit_scale=min_fit_scale,
                ),
                mode=mode,
                limits=limits.DEFAULT_LIMITS,
            )
        if not isinstance(response.result, DeskewBatchResult):
            raise CaptureError("The deskew check returned no result.")
        # The worker must have checked exactly the occurrences that carry a deskew.
        checked = [page.occurrence_id for page in response.result.pages]
        expected = {
            occurrence.occurrence_id
            for output in plan.outputs
            for occurrence in output.pages
            if occurrence.deskew_degrees
        }
        if len(checked) != len(expected) or set(checked) != expected:
            raise IsolationError("WORKER_PROTOCOL")
        if any(page.scale < min_fit_scale for page in response.result.pages):
            raise IsolationError("WORKER_PROTOCOL")
        _reject_deskew(response.result, layout)
        plan = _fitted_plan(plan, response.result, inventories)
    return plan
