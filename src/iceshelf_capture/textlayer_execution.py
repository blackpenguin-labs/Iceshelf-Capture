"""Journaled, isolated execution of textlayer-plan/3 and /4; COMPLETE is published last."""

import time
from dataclasses import asdict, replace
from pathlib import Path

from iceshelf_capture import limits
from iceshelf_capture.artifact_store import _read
from iceshelf_capture.errors import CaptureError, IsolationError
from iceshelf_capture.journal import Started
from iceshelf_capture.models_batch import CompletedOutput
from iceshelf_capture.models_textlayer import (
    LayerResult,
    LayerResultV4,
    TextLayerCompletion,
    TextLayerManifest,
    TextLayerManifestV4,
    TextLayerPlan,
    TextLayerPlanV4,
)
from iceshelf_capture.publication import canonical_json, sha256
from iceshelf_capture.resume import engine_metadata, resume_lock, run_context
from iceshelf_capture.status import MAX_JSON_BYTES
from iceshelf_capture.textlayer_planning import create_textlayer_plan, digest_plan, source_run
from iceshelf_capture.worker_protocol import WorkerRequest
from iceshelf_capture.worker_runner import inventory_snapshot_result, run_worker, staged_batch_job


def apply_textlayer_plan(
    plan: TextLayerPlan | TextLayerPlanV4,
    run_dir: Path,
    observation_paths,
    output_dir: Path,
    *,
    isolation=None,
    resume=False,
) -> TextLayerManifest | TextLayerManifestV4:
    mode = limits.DEFAULT_MODE if isolation is None else isolation
    settings = limits.DEFAULT_LIMITS
    deadline = time.monotonic() + settings.wall_seconds_per_apply

    def remaining():
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise IsolationError("WORKER_TIMEOUT")
        return replace(
            settings, wall_seconds_per_child=min(seconds, settings.wall_seconds_per_child)
        )

    with resume_lock(output_dir, resume):
        if plan.plan_digest != digest_plan(plan):
            raise CaptureError("Text-layer plan digest differs.", code="PLAN_INVALID")
        expected = create_textlayer_plan(
            run_dir,
            observation_paths,
            profiles=tuple(binding.profile_content for binding in plan.observations),
            isolation=mode,
            _remaining=remaining,
        )
        remaining()
        if plan != expected:
            raise CaptureError(
                "Text-layer plan is stale or contradicts its bound observations/run/font.",
                code="PLAN_STALE",
            )
        _, _, _, snapshots = source_run(run_dir)
        versions = engine_metadata(
            inventory_snapshot_result(
                snapshots[0], mode=mode, limits=remaining(), operation="verify"
            ).engine_versions,
            mode,
        )
        names = {o.derivative_file for o in plan.outputs if o.derivative_file is not None}
        identity = Started(
            plan_schema=plan.schema_version,
            plan_digest=plan.plan_digest,
            input_sha256=tuple(o.source_sha256 for o in plan.outputs),
            engine_versions={**versions, "glyphless_font_sha256": plan.font_sha256},
            isolation=mode,
            limits=asdict(settings),
            artifacts=(*sorted(names), "plan.json", "manifest.json", "COMPLETE"),
        )
        # Bound every wire request before reserving output space.
        for output in plan.outputs:
            if output.derivative_file:
                request = WorkerRequest(
                    operation="textlayer_verify",
                    input_path="/job/input-1.pdf",
                    input_paths=("/job/input-1.pdf", "/job/input-2.pdf"),
                    layer_output=output,
                    font_sha256=plan.font_sha256,
                )
                if len(request.model_dump_json().encode()) + 2048 > settings.request_bytes:
                    raise CaptureError("Text-layer request exceeds the worker byte limit.")
        with run_context(output_dir, resume, identity, names) as run:
            results = []
            result_model = LayerResultV4 if isinstance(plan, TextLayerPlanV4) else LayerResult

            def verify(data, source, output):
                with staged_batch_job((source, data), 0) as (paths, _):
                    return run_worker(
                        WorkerRequest(
                            operation="textlayer_verify",
                            input_path=str(paths[0]),
                            input_paths=tuple(map(str, paths)),
                            layer_output=output,
                            font_sha256=plan.font_sha256,
                        ),
                        mode=mode,
                        limits=remaining(),
                    )

            def build_manifest(outputs):
                model = (
                    TextLayerManifestV4 if isinstance(plan, TextLayerPlanV4) else TextLayerManifest
                )
                return model(
                    plan_digest=plan.plan_digest,
                    run=plan.run,
                    observations=plan.observations,
                    font_sha256=plan.font_sha256,
                    outputs=tuple(outputs),
                    engine_versions=versions,
                )

            # Read-only verification of adopted/published PDFs and metadata precedes cleanup.
            for output, source in zip(plan.outputs, snapshots, strict=True):
                if output.derivative_file:
                    existing = run.data(output.derivative_file)
                    if existing is not None:
                        verify(existing, source, output)
            run.check_json("plan.json", plan.model_dump(mode="json"))
            if "manifest.json" in run.published:
                # The manifest is published last, so every derivative it names exists.
                published = []
                for output in plan.outputs:
                    data = run.data(output.derivative_file) if output.derivative_file else None
                    if output.derivative_file and data is None:
                        raise CaptureError(
                            "Resume blocked: published metadata differs.", code="RUN_BLOCKED"
                        )
                    published.append(
                        result_model(output=output, sha256=sha256(data) if data else None)
                    )
                run.check_json("manifest.json", build_manifest(published).model_dump(mode="json"))
            run.cleanup()
            for output, source in zip(plan.outputs, snapshots, strict=True):
                name = output.derivative_file
                if name is None:
                    results.append(result_model(output=output, sha256=None))
                    continue
                data = run.data(name)
                if data is None:
                    with staged_batch_job((source,), 1) as (inputs, outputs):
                        run_worker(
                            WorkerRequest(
                                operation="textlayer_transform",
                                input_path=str(inputs[0]),
                                output_path=str(outputs[0]),
                                layer_output=output,
                                font_sha256=plan.font_sha256,
                            ),
                            mode=mode,
                            limits=remaining(),
                        )
                        data = _read(outputs[0], settings.file_size_bytes)
                    verify(data, source, output)
                remaining()
                run.stage(name, data)
                results.append(result_model(output=output, sha256=sha256(data)))
            manifest = build_manifest(results)
            for metadata in (plan, manifest):
                if len(canonical_json(metadata.model_dump(mode="json"))) + 1 > MAX_JSON_BYTES:
                    raise CaptureError("Text-layer metadata exceeds the JSON reader byte limit.")
            for name in sorted(names):
                remaining()
                run.publish(name)
            remaining()
            run.json("plan.json", plan.model_dump(mode="json"))
            run.json("manifest.json", manifest.model_dump(mode="json"))
            receipt = TextLayerCompletion(
                plan_digest=plan.plan_digest,
                manifest_sha256=sha256(
                    _read(output_dir / "manifest.json", settings.file_size_bytes)
                ),
                outputs=tuple(
                    CompletedOutput(file_name=r.output.derivative_file, sha256=r.sha256)
                    for r in results
                    if r.output.derivative_file
                ),
            )
            remaining()
            run.complete(receipt.model_dump(mode="json"))
            return manifest
