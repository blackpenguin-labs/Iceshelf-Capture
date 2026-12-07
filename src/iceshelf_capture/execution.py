"""Execute validated plans and publish a consistent derivative with COMPLETE last."""

import time
from dataclasses import asdict, replace
from pathlib import Path

from iceshelf_capture import limits
from iceshelf_capture.annotation_planning import plan_annotations
from iceshelf_capture.errors import IsolationError, output_invalid
from iceshelf_capture.feature_policy import check_features
from iceshelf_capture.feature_verification import (
    check_published_report,
    check_transform,
    make_report,
    verify_output,
)
from iceshelf_capture.form_planning import plan_form
from iceshelf_capture.journal import Started
from iceshelf_capture.limits import IsolationMode
from iceshelf_capture.models import (
    AppliedPage,
    ExcludedPage,
    Manifest,
    ManifestV2,
    PlanV2,
    ProcessingPlan,
)
from iceshelf_capture.pdf_io import _snapshot
from iceshelf_capture.planning import validate_plan
from iceshelf_capture.publication import sha256
from iceshelf_capture.resume import engine_metadata, resume_lock, run_context, verify_pdf
from iceshelf_capture.worker_protocol import WorkerRequest
from iceshelf_capture.worker_runner import inventory_snapshot_result, run_worker, staged_job


def apply_plan(
    plan: ProcessingPlan,
    input_path: Path,
    output_dir: Path,
    *,
    isolation: IsolationMode | None = None,
    resume: bool = False,
) -> Manifest | ManifestV2:
    """Apply in isolated children; COMPLETE is the success boundary."""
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

        data = _snapshot(input_path)
        inventoried = inventory_snapshot_result(data, mode=mode, limits=remaining_limits())
        check_features(inventoried.features, rewrite_only=plan.schema_version == "plan/1")
        inventory = inventoried.inventory
        rotations = validate_plan(plan, inventory)
        by_id = {page.page_id: page for page in inventory.pages}
        sources = tuple(by_id[mapping.source_page_id] for mapping in plan.output_mapping)
        expected = tuple(
            (page.rotation_clockwise + rotations.get(page.page_id, 0)) % 360 for page in sources
        )
        mapping = tuple((0, page.page_number) for page in sources)
        rewrite_only = plan.schema_version == "plan/1"
        if not rewrite_only:
            plan_annotations([inventoried], mapping)
            plan_form([inventoried.form], mapping)
        report = make_report(
            plan.plan_digest, [inventoried], [("result.pdf", mapping)], rewrite_only=rewrite_only
        )
        versions = engine_metadata(inventoried.engine_versions, mode)
        identity = Started(
            plan_schema=plan.schema_version,
            plan_digest=plan.plan_digest,
            input_sha256=(inventory.source.sha256,),
            engine_versions=versions,
            isolation=mode,
            limits=asdict(settings),
            artifacts=("result.pdf", "plan.json", "features.json", "manifest.json", "COMPLETE"),
        )
        with run_context(output_dir, resume, identity, {"result.pdf"}) as run:
            check_published_report(run, report)
            output_data = run.data("result.pdf")
            if output_data is None:
                with staged_job(data) as (source, output):
                    transformed = run_worker(
                        WorkerRequest(
                            operation="transform",
                            input_path=str(source),
                            output_path=str(output),
                            plan=plan,
                            expected_inventory=inventory,
                        ),
                        mode=mode,
                        limits=remaining_limits(),
                    )
                    check_transform(
                        transformed.result,
                        report,
                        [inventoried],
                        [("result.pdf", mapping)],
                        rewrite_only=rewrite_only,
                    )
                    with output.open("rb") as stream:
                        output_data = stream.read(settings.file_size_bytes + 1)
                    if not output_data or len(output_data) > settings.file_size_bytes:
                        raise output_invalid("output_size")
            checked = verify_pdf(
                output_data,
                expected,
                tuple(inventoried.page_digests[page.page_number - 1] for page in sources),
                mode=mode,
                limits=remaining_limits(),
            )
            verify_output(checked, [inventoried], mapping, rewrite_only=rewrite_only)
            manifest_fields = dict(
                plan_digest=plan.plan_digest,
                source=inventory.source,
                output_sha256=sha256(output_data),
                engine_versions=versions,
                pages=tuple(
                    AppliedPage(
                        occurrence_id=mapping.occurrence_id,
                        output_page_number=mapping.output_page_number,
                        source_page_id=source.page_id,
                        rotation_before_clockwise=source.rotation_clockwise,
                        delta_clockwise=rotations.get(source.page_id, 0),
                        rotation_after_clockwise=after,
                    )
                    for source, mapping, after in zip(
                        sources, plan.output_mapping, expected, strict=True
                    )
                ),
            )
            manifest: Manifest | ManifestV2
            if isinstance(plan, PlanV2):
                manifest = ManifestV2(
                    **manifest_fields,
                    excluded=tuple(
                        ExcludedPage(
                            source_page_id=item.source_page_id,
                            source_page_number=by_id[item.source_page_id].page_number,
                            reason=item.reason,
                        )
                        for item in plan.exclusions
                    ),
                )
            else:
                manifest = Manifest(**manifest_fields)
            metadata = (
                ("plan.json", plan.model_dump(mode="json")),
                ("features.json", report.model_dump(mode="json")),
                ("manifest.json", manifest.model_dump(mode="json")),
            )
            for name, value in metadata:
                run.check_json(name, value)
            # Every published artifact is verified read-only; only now mutate (#7).
            run.cleanup()
            remaining_limits()
            run.stage("result.pdf", output_data)
            remaining_limits()
            run.publish("result.pdf")
            for name, value in metadata:
                run.json(name, value)
            remaining_limits()
            run.complete(
                {
                    "schema_version": "completion/1",
                    "plan_digest": plan.plan_digest,
                    "output_sha256": manifest.output_sha256,
                    "manifest_sha256": sha256((output_dir / "manifest.json").read_bytes()),
                }
            )
            return manifest
