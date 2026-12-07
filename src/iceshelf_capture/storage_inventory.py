"""Read-only operator inventory. Capture has no evidence that authorizes releasing storage."""

import os
import re
import time
from collections.abc import Sequence
from pathlib import Path

from iceshelf_capture.errors import CaptureError
from iceshelf_capture.journal import CONTROL_DIR, JOURNAL_NAME, LOCK_NAME
from iceshelf_capture.models_batch import CompletionV2
from iceshelf_capture.status import MAX_JSON_BYTES, CompletionV1, _receipts
from iceshelf_capture.storage_intake import DIGEST, Intakes, intake, promotion, spool
from iceshelf_capture.storage_walk import DEFAULT_ENTRY_LIMIT, Scan, Section, gap, root, subdir

_RUN_FILE = re.compile(
    r"(?:result\.pdf|(?:result|searchable)-[1-9][0-9]*\.pdf|(?:plan|manifest|features)\.json)"
)

# Each observed file is blocked. Multiple independent reasons may apply to a single class.
_REASONS = {
    "intake_originals": ("restore_required", "consumer_ack_unverified"),
    "intake_records": ("restore_required", "consumer_ack_unverified"),
    "intake_staging": ("unfinished_write",),
    "spool_pending": ("producer_pending",),
    "spool_acknowledged": ("consumer_ack_unverified",),
    "quarantine": ("operator_review",),
    "promotion_receipts": ("handover_evidence_required",),
    "run_artifacts": ("restore_required", "consumer_ack_unverified"),
    "run_receipts": ("restore_required", "consumer_ack_unverified"),
    "recognition_cache": ("regeneration_unverified",),
    "host_publication": ("host_owned", "host_lease_unverified"),
}
_GROUPS = {
    "intake_store": ("intake_originals", "intake_records", "intake_staging"),
    "spool": ("spool_pending", "spool_acknowledged"),
    "promotion_state": ("quarantine", "promotion_receipts"),
    "run": ("run_artifacts", "run_receipts"),
    "recognition_store": ("recognition_cache",),
}


def _run(scan, directory, sections):
    artifacts, receipts = sections
    names = scan.names(directory, *sections)
    present = set()
    for name in names:
        if name in (CONTROL_DIR, "COMPLETE"):
            continue
        if _RUN_FILE.fullmatch(name) or (
            name.endswith(".tmp") and (_RUN_FILE.fullmatch(name[:-4]) or name == "COMPLETE.tmp")
        ):
            if scan.file(directory, name, artifacts) is not None:
                present.add(name)
                if name.endswith(".tmp"):
                    artifacts.reasons.add("unfinished_write")
        else:
            artifacts.gaps["unrecognized_entry"] += 1
    journal_observed = False
    if CONTROL_DIR in names:
        with subdir(directory, CONTROL_DIR, (artifacts, receipts)) as control:
            if control:
                scan.writer(control, LOCK_NAME, sections)
                for name in scan.names(control, artifacts):
                    if name == JOURNAL_NAME:
                        journal_observed = scan.file(control, name, artifacts) is not None
                    elif name not in (LOCK_NAME, "artifacts"):
                        artifacts.gaps["unrecognized_entry"] += 1
    if "COMPLETE" not in names:
        reason = "completion_not_observed"
        if not journal_observed:
            gap(sections, "run_identity_unverified")
    else:
        info = scan.file(directory, "COMPLETE", receipts)
        receipt = None
        if info is not None:
            receipt = scan.metadata(
                directory, "COMPLETE", info, receipts, MAX_JSON_BYTES, _receipts.validate_json
            )
        reason = "completion_unreadable_or_invalid"
        if receipt is not None:
            if isinstance(receipt, CompletionV1):
                outputs = ["result.pdf"]
            else:
                outputs = [item.file_name for item in receipt.outputs]
            if (isinstance(receipt, CompletionV2) and not outputs) or (
                len(outputs) != len(set(outputs))
                or any(not name.endswith(".pdf") for name in outputs)
            ):
                gap(sections, "invalid_completion_outputs")
            elif not ({"manifest.json", "plan.json"} | set(outputs)) <= present:
                gap(sections, "receipt_member_not_observed")
            else:
                reason = "completion_binding_unverified"
    for section in sections:
        section.reasons.add(reason)


def _cache(scan, directory, sections):
    (cache,) = sections
    with subdir(directory, CONTROL_DIR, sections) as control:
        if not control:
            return
        scan.writer(control, LOCK_NAME, sections)
        with subdir(control, "artifacts", sections) as blobs:
            if not blobs:
                return
            names = scan.names(blobs, cache)
            for name in names:
                if name == "index.jsonl" or DIGEST.fullmatch(name):
                    scan.file(blobs, name, cache)
                elif name.startswith(".blob-"):
                    scan.file(blobs, name, cache)
                    cache.reasons.add("unfinished_write")
                else:
                    cache.gaps["unrecognized_entry"] += 1
            if names and "index.jsonl" not in names:
                cache.reasons.add("cache_index_not_observed")


def storage_inventory(
    *,
    intake_store: Path | None = None,
    spool_dir: Path | None = None,
    promotion_states: Sequence[Path] = (),
    runs: Sequence[Path] = (),
    recognition_stores: Sequence[Path] = (),
    max_entries: int = DEFAULT_ENTRY_LIMIT,
    now_ns: int | None = None,
) -> dict:
    if max_entries < 1:
        raise CaptureError("The inventory entry limit must be positive.")
    specifications = (
        ("intake_store", [intake_store] if intake_store is not None else []),
        ("spool", [spool_dir] if spool_dir is not None else []),
        ("promotion_state", promotion_states),
        ("run", runs),
        ("recognition_store", recognition_stores),
    )
    if not any(paths for _, paths in specifications):
        raise CaptureError("Supply at least one storage root.")
    scan = Scan(time.time_ns() if now_ns is None else now_ns, max_entries)
    intakes = Intakes()
    classes = {key: Section() for key in _REASONS}
    capacities = []
    seen_roots = set()
    for role, paths in specifications:
        if not paths:
            continue
        keys = _GROUPS[role]
        sections = tuple(classes[key] for key in keys)
        for key in keys:
            classes[key].reasons.update(
                (*_REASONS[key], "retention_policy_unset", "lease_unverified")
            )
        for number, path in enumerate(paths, 1):
            capacity = {
                "role": role,
                "number": number,
                "available_bytes": None,
                "available_inodes": None,
            }
            capacities.append(capacity)
            with root(path, sections) as directory:
                if directory is None:
                    continue
                info = os.fstat(directory.fd)
                key = role, info.st_dev, info.st_ino
                if key in seen_roots:
                    gap(sections, "duplicate_root")
                    continue
                seen_roots.add(key)
                try:
                    fs = os.fstatvfs(directory.fd)
                    capacity["available_bytes"] = fs.f_bavail * fs.f_frsize
                    capacity["available_inodes"] = fs.f_favail if fs.f_files else None
                except OSError:
                    gap(sections, "capacity_unavailable")
                if role == "intake_store":
                    intake(scan, directory, sections, intakes)
                elif role == "spool":
                    spool(scan, directory, sections, intakes)
                elif role == "promotion_state":
                    promotion(scan, directory, sections)
                elif role == "run":
                    _run(scan, directory, sections)
                else:
                    _cache(scan, directory, sections)
    classes["host_publication"].reasons.update(_REASONS["host_publication"])
    return {
        "schema_version": "storage-inventory/1",
        "observed_at_unix_seconds": scan.now_ns // 1_000_000_000,
        "partial": any(
            item.gaps or (item.requested and not item.observed) for item in classes.values()
        ),
        "capacity": capacities,
        "classes": {
            key: item.report(external=key == "host_publication") for key, item in classes.items()
        },
    }
