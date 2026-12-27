"""Read-only run inspection: bounded JSON and streaming hashes, never PDF parsing."""

import hashlib
import os
import stat
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, TypeAdapter, ValidationError

from iceshelf_capture.artifact_store import ArtifactStore, _read, unexpected_control_entry
from iceshelf_capture.batch_planning import digest_batch_plan
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.feature_status import report_evidence
from iceshelf_capture.journal import (
    JournalState,
    Sha256,
    journal_path,
    read_journal,
    review_directory,
    writer_active,
)
from iceshelf_capture.limits import DEFAULT_LIMITS
from iceshelf_capture.models import Manifest, ManifestV2, Plan, PlanV2, Record
from iceshelf_capture.models_batch import (
    BatchManifest,
    BatchPlan,
    CompletionV2,
    ManifestV3,
    PlanV3,
)
from iceshelf_capture.models_textlayer import (
    TextLayerCompletion,
    TextLayerManifest,
    TextLayerManifestV1,
    TextLayerManifestV2,
    TextLayerManifestV4,
    TextLayerPlan,
    TextLayerPlanV1,
    TextLayerPlanV2,
    TextLayerPlanV4,
)
from iceshelf_capture.planning import digest_plan
from iceshelf_capture.provenance import verify_provenance

MAX_JSON_BYTES = 8 * 1024 * 1024
MAX_INSPECTIONS = 5
Reason = Literal[
    "journal_missing",
    "journal_invalid",
    "hash_mismatch",
    "unexpected_file",
    "complete_invalid",
    "not_a_run_directory",
    "artifact_index_invalid",
    "plan_invalid",
    "io_error",
    "writer_active",
]


class RunStatus(Record):
    schema_version: Literal["status/1"] = "status/1"
    state: Literal["complete", "resumable", "blocked"]
    reason: Reason | None = None
    published: tuple[str, ...] = ()
    staged_only: tuple[str, ...] = ()
    # None means no published plan is available, not an empty expected set.
    missing: tuple[str, ...] | None = None
    artifact_index_entries: int = 0
    artifact_missing: tuple[str, ...] = ()
    artifact_missing_count: int = 0


class CompletionV1(Record):
    schema_version: Literal["completion/1"]
    plan_digest: Sha256
    output_sha256: Sha256
    manifest_sha256: Sha256


_receipts = TypeAdapter(
    Annotated[
        CompletionV1 | CompletionV2 | TextLayerCompletion, Field(discriminator="schema_version")
    ]
)
_manifests = TypeAdapter(
    Annotated[
        Manifest
        | ManifestV2
        | BatchManifest
        | TextLayerManifestV1
        | TextLayerManifestV2
        | TextLayerManifest
        | TextLayerManifestV4,
        Field(discriminator="schema_version"),
    ]
)
_plans = TypeAdapter(
    Annotated[
        Plan
        | PlanV2
        | BatchPlan
        | TextLayerPlanV1
        | TextLayerPlanV2
        | TextLayerPlan
        | TextLayerPlanV4,
        Field(discriminator="schema_version"),
    ]
)


def _hash(path: Path) -> str:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise CaptureError("Expected a regular run file.", code="RUN_BLOCKED")
        limit = DEFAULT_LIMITS.file_size_bytes
        if os.fstat(stream.fileno()).st_size > limit:
            raise CaptureError("Run file exceeds its size limit.", code="RUN_BLOCKED")
        digest = hashlib.sha256()
        total = 0
        while data := stream.read(min(1024 * 1024, limit - total + 1)):
            total += len(data)
            if total > limit:
                raise CaptureError("Run file exceeds its size limit.", code="RUN_BLOCKED")
            digest.update(data)
    return digest.hexdigest()


def _verify_complete(output_dir: Path, journal: JournalState | None) -> tuple[str, ...]:
    receipt_data = _read(output_dir / "COMPLETE", MAX_JSON_BYTES)
    receipt = _receipts.validate_json(receipt_data)
    plan = _plans.validate_json(_read(output_dir / "plan.json", MAX_JSON_BYTES))
    if isinstance(plan, TextLayerPlanV1):
        from iceshelf_capture.textlayer_planning import digest_plan as digest_textlayer

        digest = digest_textlayer(plan)
    else:
        digest = digest_batch_plan(plan) if isinstance(plan, PlanV3) else digest_plan(plan)
    if plan.plan_digest != digest or digest != receipt.plan_digest:
        raise CaptureError("Plan digest mismatch.", code="RUN_BLOCKED")
    manifest_data = _read(output_dir / "manifest.json", MAX_JSON_BYTES)
    if hashlib.sha256(manifest_data).hexdigest() != receipt.manifest_sha256:
        raise CaptureError("Manifest hash mismatch.", code="RUN_BLOCKED")
    manifest = _manifests.validate_json(manifest_data)
    textlayer = isinstance(plan, TextLayerPlanV1)
    if textlayer != isinstance(receipt, TextLayerCompletion) or textlayer != isinstance(
        manifest, TextLayerManifestV1
    ):
        raise CaptureError("Plan, receipt and manifest families disagree.", code="RUN_BLOCKED")
    if not textlayer:
        verify_provenance(plan, manifest)
    if manifest.plan_digest != receipt.plan_digest:
        raise CaptureError("Receipt and manifest disagree.", code="RUN_BLOCKED")
    if isinstance(receipt, TextLayerCompletion):
        if (
            plan.schema_version.rsplit("/", 1)[1] != manifest.schema_version.rsplit("/", 1)[1]
            or manifest.run != plan.run
            or manifest.observations != plan.observations
            or manifest.font_sha256 != plan.font_sha256
            or tuple(r.output for r in manifest.outputs) != plan.outputs
        ):
            raise CaptureError("Text-layer metadata disagrees.", code="RUN_BLOCKED")
        outputs = {item.file_name: item.sha256 for item in receipt.outputs}
        expected = {
            r.output.derivative_file: r.sha256
            for r in manifest.outputs
            if r.output.derivative_file is not None
        }
        if outputs != expected or len(outputs) != len(receipt.outputs):
            raise CaptureError("Text-layer receipt outputs disagree.", code="RUN_BLOCKED")
    elif isinstance(receipt, CompletionV2):
        if not isinstance(manifest, ManifestV3):
            raise CaptureError("Receipt and manifest schemas disagree.", code="RUN_BLOCKED")
        outputs = {item.file_name: item.sha256 for item in receipt.outputs}
        if (
            len(outputs) != len(receipt.outputs)
            or outputs != {item.file_name: item.sha256 for item in manifest.outputs}
            or len(outputs) != len(manifest.outputs)
        ):
            raise CaptureError("Receipt and manifest outputs disagree.", code="RUN_BLOCKED")
    else:
        if (
            isinstance(manifest, (ManifestV3, TextLayerManifestV1))
            or manifest.output_sha256 != receipt.output_sha256
        ):
            raise CaptureError("Receipt and manifest outputs disagree.", code="RUN_BLOCKED")
        outputs = {manifest.output_file: receipt.output_sha256}
    for name, digest in outputs.items():
        if Path(name).name != name or name in (".", "..") or not name.endswith(".pdf"):
            raise CaptureError("Invalid output name.", code="RUN_BLOCKED")
        if _hash(output_dir / name) != digest:
            raise CaptureError("Output hash mismatch.", code="RUN_BLOCKED")
    features = report_evidence(output_dir, plan, journal, outputs)
    if journal is not None:
        # COMPLETE is the success boundary. A crash between publishing it and appending the
        # final journal record leaves completed unset; a recorded completion must match.
        if journal.started.plan_digest != receipt.plan_digest or (
            journal.completed is not None
            and journal.completed.receipt_sha256 != hashlib.sha256(receipt_data).hexdigest()
        ):
            raise CaptureError("Journal does not record this completion.", code="RUN_BLOCKED")
        # With a journal, every completed artifact needs matching journal evidence (published,
        # or staged with the same hash when the crash hit between link and record). Runs from
        # before journal/1 have no journal; their COMPLETE receipt alone is the evidence.
        evidence = {
            **outputs,
            **features,
            "plan.json": _hash(output_dir / "plan.json"),
            "manifest.json": receipt.manifest_sha256,
        }
        for name, digest in evidence.items():
            record = journal.published.get(name) or journal.staged.get(name)
            if record is None or record.sha256 != digest:
                raise CaptureError(
                    "Completed artifact lacks matching journal evidence.", code="RUN_BLOCKED"
                )
        for name, record in journal.published.items():
            if _hash(output_dir / name) != record.sha256:
                raise CaptureError("Published hash mismatch.", code="RUN_BLOCKED")
    return tuple(sorted((*outputs, *features, "plan.json", "manifest.json", "COMPLETE")))


def _unexpected(
    output_dir: Path, journal: JournalState | None, names: set[str] | None = None
) -> bool:
    if journal is None:
        if any(p.name not in (names or set()) | {".spcap"} for p in output_dir.iterdir()):
            return True
        if not (output_dir / ".spcap").exists():
            return False
    else:
        review = review_directory(output_dir, journal, names)
        if review.unexpected or (journal.completed is not None and review.leftovers):
            return True
    return unexpected_control_entry(output_dir)


def run_status(output_dir: Path) -> RunStatus:
    """Inspect without writes; operating-system errors never expose paths or exception text.

    The inspection is not one moment: a writer can go on between reading the journal and
    reviewing the directory. ``blocked`` is final for a host, so it is only reported when no
    writer holds the run lock and the journal is still the one that was read.
    """
    for _ in range(MAX_INSPECTIONS):
        before = _journal_version(output_dir)
        try:
            result = _run_status(output_dir)
        except OSError:
            result = RunStatus(state="blocked", reason="io_error")
        if result.state != "blocked" or result.reason == "not_a_run_directory":
            return result
        if writer_active(output_dir):
            break
        if _journal_version(output_dir) == before:
            return result
    return RunStatus(state="resumable", reason="writer_active")


def _journal_version(output_dir: Path) -> tuple[int, ...] | None:
    try:
        info = journal_path(output_dir).lstat()
    except OSError:
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _run_status(output_dir: Path) -> RunStatus:

    def blocked(reason: Reason) -> RunStatus:
        return RunStatus(state="blocked", reason=reason)

    if not output_dir.is_dir() or output_dir.is_symlink():
        return blocked("not_a_run_directory")
    if (output_dir / ".spcap").is_symlink():
        return blocked("journal_invalid")
    journal = None
    if journal_path(output_dir).exists() or journal_path(output_dir).is_symlink():
        try:
            if not stat.S_ISREG(journal_path(output_dir).lstat().st_mode):
                return blocked("journal_invalid")
            journal = read_journal(output_dir)
        except CaptureError:
            return blocked("journal_invalid")
    try:
        entries, artifact_missing = ArtifactStore(output_dir).inspect()
    except CaptureError:
        return blocked("artifact_index_invalid")
    counts = dict(
        artifact_index_entries=entries,
        artifact_missing=artifact_missing,
        artifact_missing_count=len(artifact_missing),
    )
    if (output_dir / "COMPLETE").exists() or (output_dir / "COMPLETE").is_symlink():
        try:
            published = _verify_complete(output_dir, journal)
            if _unexpected(output_dir, journal, set(published)):
                return blocked("unexpected_file")
        except (CaptureError, FileNotFoundError, ValidationError):
            return blocked("complete_invalid")
        return RunStatus(state="complete", published=published, missing=(), **counts)
    if journal is None:
        return blocked("journal_missing")
    if journal.completed is not None:
        return blocked("complete_invalid")
    try:
        for name, record in journal.published.items():
            if _hash(output_dir / name) != record.sha256:
                return blocked("hash_mismatch")
    except (FileNotFoundError, CaptureError):
        return blocked("hash_mismatch")
    missing = None
    expected = set(journal.started.artifacts)
    if "plan.json" in journal.published:
        try:
            plan = _plans.validate_json(_read(output_dir / "plan.json", MAX_JSON_BYTES))
            if (
                plan.plan_digest != journal.started.plan_digest
                or plan.schema_version != journal.started.plan_schema
            ):
                return blocked("plan_invalid")
            declared = {"manifest.json", "COMPLETE", "plan.json"}
            if isinstance(plan, TextLayerPlanV1):
                declared.update(o.derivative_file for o in plan.outputs if o.derivative_file)
            elif isinstance(plan, PlanV3):
                declared.update(item.file_name for item in plan.outputs)
            else:
                declared.add("result.pdf")
            if not isinstance(plan, TextLayerPlanV1) and "features.json" in expected:
                declared.add("features.json")
            if declared != expected:
                return blocked("plan_invalid")
            missing = tuple(
                sorted(
                    expected
                    - journal.published.keys()
                    - set(review_directory(output_dir, journal).adoptable)
                )
            )
        except (FileNotFoundError, CaptureError, ValidationError):
            return blocked("plan_invalid")
    try:
        if _unexpected(output_dir, journal, expected):
            return blocked("unexpected_file")
        adopted = set(review_directory(output_dir, journal, expected).adoptable)
    except CaptureError:
        return blocked("hash_mismatch")
    published = set(journal.published) | adopted
    return RunStatus(
        state="resumable",
        published=tuple(sorted(published)),
        staged_only=tuple(sorted(journal.staged.keys() - published)),
        missing=missing,
        **counts,
    )
