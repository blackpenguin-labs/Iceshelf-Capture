"""Validate completed run/observation bindings and build a deterministic plan."""

from pathlib import Path
from typing import Annotated

from pydantic import Field, TypeAdapter

from iceshelf_capture import deskew, limits
from iceshelf_capture.artifact_store import _read
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.models_batch import (
    BatchManifest,
    BatchPlan,
    CompletedOutput,
    DeskewRecord,
    ManifestV4,
    PlanV4,
)
from iceshelf_capture.models_observation import ObservationSet
from iceshelf_capture.models_recognition import RecognitionProfile, profile_digest
from iceshelf_capture.models_textlayer import (
    LayerOutput,
    LayerOutputV4,
    LayerPage,
    LayerPageV4,
    ObservationBinding,
    RunBinding,
    TextLayerPlan,
    TextLayerPlanV4,
    TextLine,
)
from iceshelf_capture.ocr_limits import OVERFLOW
from iceshelf_capture.publication import canonical_json, sha256
from iceshelf_capture.recognition import check_stored_comparison
from iceshelf_capture.status import MAX_JSON_BYTES, run_status
from iceshelf_capture.textlayer_stream import alphabet, program
from iceshelf_capture.worker_protocol import Engine, WorkerRequest
from iceshelf_capture.worker_runner import (
    inventory_snapshot_result,
    run_worker,
    staged_batch_job,
    staged_job,
)

# Room for the other fields of a worker request, as in Apply's own check of its requests.
REQUEST_OVERHEAD = 2048
# Planned pages that one worker checks. Reading text back costs about 20 microseconds of its 30
# CPU seconds for each character, so this leaves room for a host that is four times slower. A page
# with the most characters that recognition writes (``ocr_limits``) fits when they are printable
# characters of the BMP.
CHECK_BYTES = 256 * 1024


def digest_plan(plan: TextLayerPlan | TextLayerPlanV4) -> str:
    return sha256(canonical_json(plan.model_dump(mode="json", exclude={"plan_digest"})))


_run_manifests = TypeAdapter(Annotated[BatchManifest, Field(discriminator="schema_version")])
_run_plans = TypeAdapter(Annotated[BatchPlan, Field(discriminator="schema_version")])


def _deskew_consistent(mapped, occurrence) -> bool:
    """manifest/4 through /6 deskew provenance must match the plan occurrence angle and scale.

    The full record (matrix and P/S hashes) is validated against the actual run output
    pages by the ``deskew_provenance`` worker before any quad is mapped.
    """
    degrees = getattr(occurrence, "deskew_degrees", 0.0)
    if degrees == 0:
        return mapped.deskew is None
    return (
        mapped.deskew is not None
        and mapped.deskew.degrees == degrees
        and getattr(mapped.deskew, "scale", 1.0) == getattr(occurrence, "deskew_scale", 1.0)
    )


def _page_record(mapped) -> DeskewRecord | None:
    """The textlayer-plan/4 deskew record of a run page.

    A manifest/5 or /6 record also carries the fit scale; the text-layer page keeps the
    textlayer-plan/4 shape (angle, matrix, P/S hashes). The matrix already includes the
    scale, and the run's manifest hash binds the full record through the run binding.
    """
    record = getattr(mapped, "deskew", None)
    if record is None:
        return None
    return DeskewRecord(
        degrees=record.degrees,
        matrix=record.matrix,
        prefix_sha256=record.prefix_sha256,
        suffix_sha256=record.suffix_sha256,
    )


def source_run(directory: Path):
    state = run_status(directory).state
    if state != "complete":
        # A blocked run needs an operator; an unfinished one is finished first by the caller.
        raise CaptureError(
            "Text layer requires a verified completed plan/3 run.",
            code="RUN_BLOCKED" if state == "blocked" else "REJECTED",
        )
    raw = _read(directory / "manifest.json", MAX_JSON_BYTES)
    manifest = _run_manifests.validate_json(raw)
    original_plan = _run_plans.validate_json(_read(directory / "plan.json", MAX_JSON_BYTES))
    if (
        manifest.inputs != original_plan.inputs
        or len(manifest.outputs) != len(original_plan.outputs)
        or isinstance(original_plan, PlanV4) != isinstance(manifest, ManifestV4)
        or original_plan.schema_version.split("/")[1] != manifest.schema_version.split("/")[1]
    ):
        raise CaptureError("Run manifest contradicts its composition plan.", code="RUN_BLOCKED")
    for actual, declared in zip(manifest.outputs, original_plan.outputs, strict=True):
        if (
            actual.output_id != declared.output_id
            or actual.file_name != declared.file_name
            or actual.page_count != len(declared.pages)
            or len(actual.pages) != len(declared.pages)
        ):
            raise CaptureError(
                "Run output mapping contradicts its composition plan.", code="RUN_BLOCKED"
            )
        for mapped, occurrence in zip(actual.pages, declared.pages, strict=True):
            if (
                any(
                    getattr(mapped, field) != getattr(occurrence, field)
                    for field in (
                        "occurrence_id",
                        "output_page_number",
                        "source_page_id",
                        "delta_clockwise",
                        "is_copy",
                    )
                )
                or (mapped.rotation_before_clockwise + mapped.delta_clockwise) % 360
                != mapped.rotation_after_clockwise
                or (
                    isinstance(original_plan, PlanV4) and not _deskew_consistent(mapped, occurrence)
                )
            ):
                raise CaptureError(
                    "Run page occurrence contradicts its composition plan.", code="RUN_BLOCKED"
                )
    binding = RunBinding(
        manifest_sha256=sha256(raw),
        receipt_sha256=sha256(_read(directory / "COMPLETE", MAX_JSON_BYTES)),
        outputs=tuple(
            CompletedOutput(file_name=o.file_name, sha256=o.sha256) for o in manifest.outputs
        ),
    )
    snapshots = []
    for index, output in enumerate(manifest.outputs, 1):
        if output.file_name != f"result-{index}.pdf":
            raise CaptureError("Run output file mapping is invalid.", code="RUN_BLOCKED")
        data = _read(directory / output.file_name, limits.DEFAULT_LIMITS.file_size_bytes)
        if sha256(data) != output.sha256:
            raise CaptureError("Run output hash differs from the manifest.", code="RUN_BLOCKED")
        snapshots.append(data)
    return manifest, original_plan, binding, snapshots


def observations(paths, manifest, profiles):
    by_digest = {profile_digest(profile): profile for profile in profiles}
    inputs = {item.source.sha256: item.source.page_count for item in manifest.inputs}
    bindings, by_page = [], {}
    for path in paths:
        raw = _read(path, MAX_JSON_BYTES)
        observed = ObservationSet.model_validate_json(raw)
        if (
            observed.source_sha256 not in inputs
            or observed.profile is None
            or observed.profile_sha256 is None
            or len(set(observed.pages)) != len(observed.pages)
            or any(p > inputs[observed.source_sha256] for p in observed.pages)
        ):
            raise CaptureError("Observation set has an invalid source/profile/page binding.")
        profile = by_digest.get(observed.profile_sha256)
        if (
            profile is None
            or profile.name != observed.profile.name
            or profile.revision != observed.profile.revision
        ):
            raise CaptureError(
                "Observation profile hash/name/revision does not match a supplied profile."
            )
        bindings.append(
            ObservationBinding(
                sha256=sha256(raw),
                source_sha256=observed.source_sha256,
                profile=observed.profile,
                profile_sha256=observed.profile_sha256,
                profile_content=profile,
            )
        )
        grouped = {f"sha256:{observed.source_sha256}:page:{p}": [] for p in observed.pages}
        for item in observed.observations:
            if (
                item.source_sha256 != observed.source_sha256
                or item.source_page_id not in grouped
                or item.profile != observed.profile
            ):
                raise CaptureError("Observation has a contradictory page/profile binding.")
            grouped[item.source_page_id].append(item)
        for page_id, items in grouped.items():
            if page_id in by_page:
                raise CaptureError("Ambiguous observation binding for source page.")
            sources = [item for item in items if item.kind == "text_source"]
            lines = [item for item in items if item.kind == "ocr_text"]
            if len(sources) > 1 or (lines and len(sources) != 1):
                raise CaptureError("Missing or contradictory text-source observation.")
            if sources:
                source = sources[0].text_source
                if lines and (source.decision != "ocr" or source.status != "complete"):
                    raise CaptureError("OCR lines contradict text-source completeness.")
            if lines and (
                profile.ocr is None
                or any(not line.value or line.confidence is None for line in lines)
            ):
                raise CaptureError(
                    "OCR lines require an OCR profile, nonempty text and confidence."
                )
            check_stored_comparison(observed, int(page_id.rpartition(":")[2]), profile)
            by_page[page_id] = (sources, lines, profile)
    if len({item.sha256 for item in bindings}) != len(bindings):
        raise CaptureError("Duplicate observation set.")
    return tuple(bindings), by_page


def _unverifiable(data, output, font_sha256, mode, remaining) -> dict[str, str]:
    """The pages whose text Apply's own check would refuse, with the reason to skip them.

    The pages go to the worker in as many requests as their text needs. A page that alone is
    too large for one is not checked.
    """
    refused: dict[str, str] = {}
    batches: list[list] = [[]]
    empty = output.model_copy(update={"pages": ()})
    space = remaining().request_bytes - REQUEST_OVERHEAD - len(empty.model_dump_json().encode())
    space = min(space, CHECK_BYTES)
    used = 0
    for page in output.pages:
        if page.decision == "skip":
            continue
        size = len(page.model_dump_json().encode()) + 1
        if size > space:
            refused[str(page.page_number)] = "unverifiable_text"
            continue
        if used + size > space:
            batches.append([])
            used = 0
        batches[-1].append(page)
        used += size
    if not batches[0]:
        return refused
    with staged_job(data) as (path, _):
        for batch in batches:
            result = run_worker(
                WorkerRequest(
                    operation="textlayer_text",
                    input_path=str(path),
                    layer_output=output.model_copy(update={"pages": tuple(batch)}),
                    font_sha256=font_sha256,
                ),
                mode=mode,
                limits=remaining(),
            ).result
            if not isinstance(result, Engine) or result.name != "textlayer-text":
                raise CaptureError("Missing text-layer text check.")
            refused.update(result.parameters)
    return refused


def create_textlayer_plan(
    run_dir: Path,
    observation_paths,
    *,
    profiles: tuple[RecognitionProfile, ...],
    isolation=None,
    _remaining=None,
) -> TextLayerPlan | TextLayerPlanV4:
    mode = limits.DEFAULT_MODE if isolation is None else isolation
    remaining = _remaining or (lambda: limits.DEFAULT_LIMITS)
    manifest, original_plan, binding, snapshots = source_run(run_dir)
    # A run whose manifest/4 carries any deskew record plans as textlayer-plan/4 (pages
    # with per-page deskew provenance); every other run stays byte-identical
    # textlayer-plan/3, so historical /2 and /3 artifacts keep their digests.
    deskewed = any(
        getattr(mapped, "deskew", None) is not None
        for output in manifest.outputs
        for mapped in output.pages
    )
    page_model = LayerPageV4 if deskewed else LayerPage
    output_model = LayerOutputV4 if deskewed else LayerOutput
    plan_model = TextLayerPlanV4 if deskewed else TextLayerPlan
    bound, by_page = observations(observation_paths, manifest, profiles)
    if deskewed:
        # The manifest's deskew provenance is validated against the actual run output
        # pages in a fresh worker before any quad is mapped through the record.
        with staged_batch_job(tuple(snapshots), 0) as (paths, _):
            run_worker(
                WorkerRequest(
                    operation="deskew_provenance",
                    input_path=str(paths[0]),
                    input_paths=tuple(map(str, paths)),
                    batch_plan=original_plan,
                    deskew_records=tuple(
                        mapped.deskew
                        for output in manifest.outputs
                        for mapped in output.pages
                        if getattr(mapped, "deskew", None) is not None
                    ),
                    mode=mode,
                ),
                mode=mode,
                limits=remaining(),
            )
    with staged_job(b"font") as (source_path, _):
        response = run_worker(
            WorkerRequest(operation="textlayer_font", input_path=str(source_path)),
            mode=mode,
            limits=remaining(),
        )
    if not isinstance(response.result, Engine):
        raise CaptureError("Missing glyphless font provenance.")
    font_sha256 = response.result.parameters["sha256"]
    inputs = {item.input_id: item.source for item in manifest.inputs}
    outputs = []
    for index, (output, data) in enumerate(zip(manifest.outputs, snapshots, strict=True), 1):
        checked = inventory_snapshot_result(data, mode=mode, limits=remaining(), operation="verify")
        if len(checked.inventory.pages) != len(output.pages):
            raise CaptureError("Run page mapping differs from its PDF.", code="RUN_BLOCKED")
        with staged_job(data) as (path, _):
            state = run_worker(
                WorkerRequest(operation="textlayer_state", input_path=str(path)),
                mode=mode,
                limits=remaining(),
            ).result
        if not isinstance(state, Engine) or state.name != "textlayer-state":
            raise CaptureError("Missing text-layer graphics-state inventory.")
        pages = []
        for number, (mapped, page, digest) in enumerate(
            zip(output.pages, checked.inventory.pages, checked.page_digests, strict=True), 1
        ):
            source = inputs[mapped.input_id]
            if (
                mapped.output_page_number != number
                or mapped.source_page_id != f"{mapped.input_id}:page:{mapped.source_page_number}"
                or not 1 <= mapped.source_page_number <= source.page_count
                or mapped.rotation_after_clockwise != page.rotation_clockwise
            ):
                raise CaptureError("Run source-page mapping is contradictory.", code="RUN_BLOCKED")
            page_id = f"sha256:{source.sha256}:page:{mapped.source_page_number}"
            records, lines, profile = by_page.get(page_id, ([], [], None))
            confidence = (
                sum(line.confidence * len(line.value) for line in lines)
                / sum(len(line.value) for line in lines)
                if lines
                else None
            )
            threshold = profile.ocr.min_confidence if lines else None
            reason, decision, selected = "no_observation", "skip", ()
            if records:
                text_source = records[0].text_source
                reason = (
                    text_source.page_class
                    if text_source.page_class in ("native", "hybrid")
                    else "incomplete"
                    if text_source.status == "incomplete"
                    else "not_required"
                    if text_source.status == "not_required"
                    else "ocr"
                )
                if reason == "ocr" and not lines:
                    reason = "no_text"
                elif reason == "ocr" and confidence < threshold:
                    reason = "low_confidence"
                if reason == "ocr":
                    reason = state.parameters.get(str(number), reason)
                if reason == "ocr":
                    decision = "add"
                    # On a deskewed page the ink moved through the deskew matrix, so the
                    # OCR quads follow the same matrix before writing and placement checks.
                    record = getattr(mapped, "deskew", None)  # matrix = written coefficients
                    selected = tuple(
                        TextLine(
                            text=line.value,
                            polygon=(
                                line.location
                                if record is None
                                else deskew.map_page_polygon(
                                    record.matrix, page.media_box, line.location
                                )
                            ),
                        )
                        for line in lines
                    )
                    if any(
                        line.raster is None
                        or any(
                            abs(a - b) > 0.001
                            for a, b in zip(line.raster.media_box, page.media_box, strict=True)
                        )
                        for line in lines
                    ):
                        raise CaptureError("OCR line geometry differs from the run page.")
            pages.append(
                page_model(
                    page_number=number,
                    source_page_id=page_id,
                    is_copy=mapped.is_copy,
                    media_box=page.media_box,
                    rotation_clockwise=page.rotation_clockwise,
                    source_digest=digest,
                    decision=decision,
                    reason=reason,
                    lines=selected,
                    stream_sha256=None,
                    line_count=len(selected),
                    ocr_confidence=confidence,
                    min_confidence=threshold,
                    ocr_truncated=True if records and OVERFLOW in records[0].review else None,
                    **({"deskew": _page_record(mapped)} if deskewed else {}),
                )
            )
        planned = output_model(
            source_file=output.file_name,
            source_sha256=output.sha256,
            derivative_file=None,
            pages=tuple(pages),
        )
        refused = _unverifiable(
            data, planned, response.result.parameters["sha256"], mode, remaining
        )
        pages = [
            page.model_copy(
                update={
                    "decision": "skip",
                    "reason": refused[str(page.page_number)],
                    "lines": (),
                    "line_count": 0,
                }
            )
            if str(page.page_number) in refused
            else page
            for page in pages
        ]
        codes = alphabet(pages)
        pages = tuple(
            page_model.model_validate(
                {
                    **p.model_dump(),
                    "stream_sha256": sha256(program(p, codes)) if p.decision == "add" else None,
                }
            )
            for p in pages
        )
        outputs.append(
            output_model(
                source_file=output.file_name,
                source_sha256=output.sha256,
                derivative_file=f"searchable-{index}.pdf"
                if any(p.decision == "add" for p in pages)
                else None,
                pages=pages,
            )
        )
    plan = plan_model(
        run=binding,
        observations=bound,
        font_sha256=font_sha256,
        outputs=tuple(outputs),
        plan_digest="0" * 64,
    )
    return plan_model.model_validate({**plan.model_dump(), "plan_digest": digest_plan(plan)})
