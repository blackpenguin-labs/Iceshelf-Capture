"""Parent-only plan/3 Apply orchestration and exclusive group publication."""

import time
from collections.abc import Sequence
from dataclasses import asdict, replace
from pathlib import Path

from iceshelf_capture import deskew, limits
from iceshelf_capture.annotation_planning import plan_batch_annotations
from iceshelf_capture.batch_planning import (
    MAX_INPUTS,
    MAX_OUTPUTS,
    MAX_PLAN_PAGES,
    MAX_TOTAL_INPUT_BYTES,
    check_batch_limits,
    validate_batch_plan,
)
from iceshelf_capture.errors import CaptureError, IsolationError, output_invalid
from iceshelf_capture.feature_policy import check_features
from iceshelf_capture.feature_verification import (
    check_published_report,
    check_transform,
    make_report,
    verify_output,
)
from iceshelf_capture.form_planning import deskew_pages, plan_batch_forms
from iceshelf_capture.journal import Started
from iceshelf_capture.limits import IsolationMode
from iceshelf_capture.models_batch import (
    AppliedDeskewOccurrence,
    AppliedDeskewOccurrenceV5,
    AppliedDeskewOccurrenceV6,
    AppliedOccurrence,
    BatchManifest,
    BatchPlan,
    CompletedOutput,
    CompletionV2,
    DeskewRecord,
    DeskewRecordV5,
    DeskewRecordV6,
    ExcludedInstance,
    ManifestV3,
    ManifestV4,
    ManifestV5,
    ManifestV6,
    OutputResult,
    OutputResultV4,
    OutputResultV5,
    OutputResultV6,
    PlanV3,
    PlanV4,
    PlanV5,
    PlanV6,
)
from iceshelf_capture.pdf_io import _snapshot
from iceshelf_capture.publication import sha256
from iceshelf_capture.resume import (
    check_pdf,
    engine_metadata,
    resume_lock,
    run_context,
    verify_pdf,
)
from iceshelf_capture.worker_protocol import (
    BatchVerification,
    DeskewBatchResult,
    DeskewPageResult,
    WorkerRequest,
)
from iceshelf_capture.worker_runner import inventory_snapshot_result, run_worker, staged_batch_job

_MANIFEST_MODELS = {PlanV3: ManifestV3, PlanV4: ManifestV4, PlanV5: ManifestV5, PlanV6: ManifestV6}
_RESULT_MODELS = {
    PlanV3: OutputResult,
    PlanV4: OutputResultV4,
    PlanV5: OutputResultV5,
    PlanV6: OutputResultV6,
}


def _applied_pages(plan, pages, deskew_info) -> tuple[AppliedOccurrence, ...]:
    """The manifest page records of one output; plan/4 and later add the deskew record."""
    applied = []
    for item in pages:
        fields = dict(
            occurrence_id=item.occurrence.occurrence_id,
            output_page_number=item.occurrence.output_page_number,
            source_page_id=item.occurrence.source_page_id,
            input_id=plan.inputs[item.input_index].input_id,
            source_page_number=item.source.page_number,
            rotation_before_clockwise=item.source.rotation_clockwise,
            delta_clockwise=item.occurrence.delta_clockwise,
            rotation_after_clockwise=item.rotation_after,
            is_copy=item.occurrence.is_copy,
        )
        info = deskew_info.get(item.occurrence.occurrence_id) if item.deskew_degrees else None
        if isinstance(plan, PlanV5 | PlanV6):
            record_model, page_model = (
                (DeskewRecordV6, AppliedDeskewOccurrenceV6)
                if isinstance(plan, PlanV6)
                else (DeskewRecordV5, AppliedDeskewOccurrenceV5)
            )
            record = None
            if info is not None:
                record = record_model(
                    degrees=info.degrees,
                    scale=info.scale,
                    matrix=info.matrix,
                    prefix_sha256=info.prefix_sha256,
                    suffix_sha256=info.suffix_sha256,
                )
            applied.append(page_model(**fields, deskew=record))
        elif isinstance(plan, PlanV4):
            record = None
            if info is not None:
                record = DeskewRecord(
                    degrees=info.degrees,
                    matrix=info.matrix,
                    prefix_sha256=info.prefix_sha256,
                    suffix_sha256=info.suffix_sha256,
                )
            applied.append(AppliedDeskewOccurrence(**fields, deskew=record))
        else:
            applied.append(AppliedOccurrence(**fields))
    return tuple(applied)


def _output_result(plan, declared, data: bytes, pages):
    return _RESULT_MODELS[type(plan)](
        output_id=declared.output_id,
        file_name=declared.file_name,
        sha256=sha256(data),
        page_count=len(pages),
        pages=pages,
    )


def _deskew_check(
    plan, snapshots, inventories, mode, remaining_limits
) -> dict[str, DeskewPageResult]:
    """Fresh-worker validation of every deskewed occurrence; returns per-occurrence info.

    Apply re-runs the compose-time checks against the exact staged inputs, so a stale or
    edited plan cannot reach the writer, and collects the matrix, P/S hashes, and the
    expected derivative page digest for verification.
    """
    if not isinstance(plan, PlanV4):
        return {}
    expected = {
        occurrence.occurrence_id: getattr(occurrence, "deskew_scale", 1.0)
        for output in plan.outputs
        for occurrence in output.pages
        if occurrence.deskew_degrees
    }
    if not expected:
        return {}
    with staged_batch_job(tuple(snapshots), 0) as (sources, _):
        response = run_worker(
            WorkerRequest(
                operation="deskew_check",
                input_path=str(sources[0]),
                input_paths=tuple(map(str, sources)),
                batch_plan=plan,
                expected_inventories=tuple(inventories),
                mode=mode,
            ),
            mode=mode,
            limits=remaining_limits(),
        )
    if not isinstance(response.result, DeskewBatchResult):
        raise IsolationError("WORKER_PROTOCOL")
    info = {}
    for page in response.result.pages:
        if not page.accepted:
            raise CaptureError(
                f"Plan deskew rejected for {page.occurrence_id}: "
                + deskew.rejection_reason(page.reason, page.degrees, page.scale, page.margin_pt)
                + ".",
                code="DESKEW_REJECTED",
            )
        info[page.occurrence_id] = page
    # The worker must have checked exactly the scale the plan binds.
    if {key: page.scale for key, page in info.items()} != expected:
        raise IsolationError("WORKER_PROTOCOL")
    return info


def apply_batch_plan(
    plan: BatchPlan,
    input_paths: Sequence[Path],
    output_dir: Path,
    *,
    isolation: IsolationMode | None = None,
    resume: bool = False,
) -> BatchManifest:
    """Publish COMPLETE only after every output has passed fresh-worker verification."""
    with resume_lock(output_dir, resume):
        mode = limits.DEFAULT_MODE if isolation is None else isolation
        settings = limits.DEFAULT_LIMITS
        deadline = time.monotonic() + settings.wall_seconds_per_apply

        def remaining_limits():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise IsolationError("WORKER_TIMEOUT")
            return replace(
                settings, wall_seconds_per_child=min(settings.wall_seconds_per_child, remaining)
            )

        if len(input_paths) != len(plan.inputs):
            raise CaptureError("The number of inputs differs from the plan.", code="PLAN_STALE")
        if not 1 <= len(input_paths) <= MAX_INPUTS:
            raise CaptureError(f"A batch needs between 1 and {MAX_INPUTS} input PDFs.")
        snapshots = []
        inventories = []
        source_digests = []
        input_results = []
        worker_versions = []
        total_bytes = 0
        for path in input_paths:
            remaining_limits()
            data = _snapshot(path)
            total_bytes += len(data)
            if total_bytes > MAX_TOTAL_INPUT_BYTES:
                raise CaptureError("Batch inputs exceed 268435456 bytes (256 MiB) in total.")
            snapshots.append(data)
            inventoried = inventory_snapshot_result(data, mode=mode, limits=remaining_limits())
            check_features(inventoried.features, rewrite_only=False)
            input_results.append(inventoried)
            inventories.append(inventoried.inventory)
            worker_versions.append(inventoried.engine_versions)
            source_digests.append(inventoried.page_digests)
            check_batch_limits(inventories)
        resolved = validate_batch_plan(plan, inventories)
        plan_batch_annotations(input_results, resolved)
        plan_batch_forms(resolved, [item.form for item in input_results])
        deskew_info = _deskew_check(plan, snapshots, inventories, mode, remaining_limits)

        def expected_digests(pages) -> tuple[str, ...]:
            return tuple(
                deskew_info[item.occurrence.occurrence_id].expected_digest
                if item.deskew_degrees
                else source_digests[item.input_index][item.source.page_number - 1]
                for item in pages
            )

        remaining_limits()
        results = []
        with staged_batch_job(snapshots, len(plan.outputs)) as (sources, outputs):
            request = WorkerRequest(
                operation="transform_batch",
                input_path=str(sources[0]),
                input_paths=tuple(map(str, sources)),
                output_paths=tuple(map(str, outputs)),
                batch_plan=plan,
                expected_inventories=tuple(inventories),
                mode=mode,
                limits=remaining_limits(),
            )
            # Reserve room for the runner's updated remaining wall-clock limit. Strict-mode
            # paths are shorter than these staging paths, so cannot increase the payload.
            if len(request.model_dump_json().encode()) + 1024 > min(
                settings.request_bytes, limits.DEFAULT_LIMITS.request_bytes
            ):
                raise CaptureError("Transform request exceeds the worker request byte limit.")
            remaining_limits()
            if any(item != worker_versions[0] for item in worker_versions):
                raise IsolationError("WORKER_PROTOCOL")
            versions = engine_metadata(worker_versions[0], mode)
            mappings = tuple(
                tuple((item.input_index, item.source.page_number) for item in pages)
                for pages in resolved
            )
            report = make_report(
                plan.plan_digest,
                input_results,
                tuple(
                    (o.file_name, mapping, deskew_pages(pages))
                    for o, mapping, pages in zip(plan.outputs, mappings, resolved, strict=True)
                ),
                rewrite_only=False,
            )
            identity = Started(
                plan_schema=plan.schema_version,
                plan_digest=plan.plan_digest,
                input_sha256=tuple(item.source.sha256 for item in inventories),
                engine_versions=versions,
                isolation=mode,
                limits={
                    **asdict(settings),
                    "batch_inputs": float(MAX_INPUTS),
                    "batch_outputs": float(MAX_OUTPUTS),
                    "batch_pages": float(MAX_PLAN_PAGES),
                    "batch_input_bytes": float(MAX_TOTAL_INPUT_BYTES),
                },
                artifacts=(
                    *(o.file_name for o in plan.outputs),
                    "plan.json",
                    "features.json",
                    "manifest.json",
                    "COMPLETE",
                ),
            )
            if isinstance(plan, PlanV4) and deskew_info:
                # Preflight the fresh deskew verification before reserving the run
                # directory: a legal batch sends every source plus every derivative
                # output (up to MAX_INPUTS + MAX_OUTPUTS paths) in one request. Strict
                # mode rewrites the paths exactly like this probe; other modes use
                # longer staging paths, covered by the reserved byte slack.
                probe = WorkerRequest(
                    operation="deskew_verify",
                    input_path="/job/input-1.pdf",
                    input_paths=tuple(
                        f"/job/input-{number}.pdf"
                        for number in range(1, len(plan.inputs) + len(plan.outputs) + 1)
                    ),
                    batch_plan=plan,
                    mode=mode,
                )
                if len(probe.model_dump_json().encode()) + 2048 > settings.request_bytes:
                    raise CaptureError(
                        "Deskew verification request exceeds the worker request byte limit."
                    )
            with run_context(
                output_dir, resume, identity, {o.file_name for o in plan.outputs}
            ) as run:
                check_published_report(run, report)
                for declared, pages, mapping in zip(plan.outputs, resolved, mappings, strict=True):
                    existing = run.data(declared.file_name)
                    if existing is not None:
                        checked = verify_pdf(
                            existing,
                            tuple(item.rotation_after for item in pages),
                            expected_digests(pages),
                            mode=mode,
                            limits=remaining_limits(),
                        )
                        verify_output(
                            checked,
                            input_results,
                            mapping,
                            rewrite_only=False,
                            deskewed=deskew_pages(pages),
                        )
                if any(item.file_name not in run.published for item in plan.outputs):
                    transformed = run_worker(request, mode=mode, limits=remaining_limits())
                    check_transform(
                        transformed.result,
                        report,
                        input_results,
                        tuple(
                            (o.file_name, m) for o, m in zip(plan.outputs, mappings, strict=True)
                        ),
                        rewrite_only=False,
                    )
                for declared, output in zip(plan.outputs, outputs, strict=True):
                    existing = run.data(declared.file_name)
                    if existing is not None:
                        output.write_bytes(existing)
                # One fresh worker verifies the entire group, separate from transformation.
                verified = run_worker(
                    WorkerRequest(
                        operation="verify_batch",
                        input_path=str(outputs[0]),
                        input_paths=tuple(map(str, outputs)),
                    ),
                    mode=mode,
                    limits=remaining_limits(),
                ).result
                if not isinstance(verified, BatchVerification) or len(verified.outputs) != len(
                    outputs
                ):
                    raise output_invalid("batch_verification")
                checked_outputs = []
                for declared, path, pages, checked, mapping in zip(
                    plan.outputs, outputs, resolved, verified.outputs, mappings, strict=True
                ):
                    with path.open("rb") as stream:
                        data = stream.read(settings.file_size_bytes + 1)
                    if not data or len(data) > settings.file_size_bytes:
                        raise output_invalid("output_size")
                    check_pdf(
                        checked,
                        data,
                        tuple(item.rotation_after for item in pages),
                        expected_digests(pages),
                    )
                    verify_output(
                        checked,
                        input_results,
                        mapping,
                        rewrite_only=False,
                        deskewed=deskew_pages(pages),
                    )
                    remaining_limits()
                    checked_outputs.append((declared, pages, data))
                if deskew_info:
                    derivatives = tuple(item[2] for item in checked_outputs)
                    with staged_batch_job((*snapshots, *derivatives), 0) as (paths, _):
                        run_worker(
                            WorkerRequest(
                                operation="deskew_verify",
                                input_path=str(paths[0]),
                                input_paths=tuple(map(str, paths)),
                                batch_plan=plan,
                                mode=mode,
                            ),
                            mode=mode,
                            limits=remaining_limits(),
                        )
                for declared, pages, data in checked_outputs:
                    results.append(
                        _output_result(
                            plan, declared, data, _applied_pages(plan, pages, deskew_info)
                        )
                    )
                instance_pages = {
                    f"{declared.input_id}:page:{page.page_number}": (
                        declared.input_id,
                        page.page_number,
                    )
                    for declared, inventory in zip(plan.inputs, inventories, strict=True)
                    for page in inventory.pages
                }
                manifest = _MANIFEST_MODELS[type(plan)](
                    plan_digest=plan.plan_digest,
                    inputs=plan.inputs,
                    outputs=tuple(results),
                    excluded=tuple(
                        ExcludedInstance(
                            source_page_id=item.source_page_id,
                            input_id=instance_pages[item.source_page_id][0],
                            source_page_number=instance_pages[item.source_page_id][1],
                            reason=item.reason,
                        )
                        for item in plan.exclusions
                    ),
                    engine_versions=versions,
                )
                metadata = (
                    ("plan.json", plan.model_dump(mode="json")),
                    ("features.json", report.model_dump(mode="json")),
                    ("manifest.json", manifest.model_dump(mode="json")),
                )
                for name, value in metadata:
                    run.check_json(name, value)
                # Every published artifact is now verified read-only (journal hashes,
                # fresh PDF and deskew resource checks, metadata), so the first workspace
                # mutation may happen: torn-tail repair, leftover cleanup, re-publication.
                run.cleanup()
                for declared, _, data in checked_outputs:
                    run.stage(declared.file_name, data)
                for result in results:
                    remaining_limits()
                    run.publish(result.file_name)
                for name, value in metadata:
                    remaining_limits()
                    run.json(name, value)
                remaining_limits()
                receipt = CompletionV2(
                    plan_digest=plan.plan_digest,
                    manifest_sha256=sha256((output_dir / "manifest.json").read_bytes()),
                    outputs=tuple(
                        CompletedOutput(file_name=item.file_name, sha256=item.sha256)
                        for item in results
                    ),
                )
                remaining_limits()
                run.complete(receipt.model_dump(mode="json"))
                return manifest
