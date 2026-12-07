"""Classify intake, spool and promotion storage using their producer-side records."""

import os
import re
import stat
from dataclasses import dataclass, field

from iceshelf_capture.intake_spool import MAX_BATCH_FILES, MAX_MANIFEST_BYTES, display_name
from iceshelf_capture.intake_store import MAX_RECORD_BYTES, SPOOL_LOCK_NAME, STORE_LOCK_NAME
from iceshelf_capture.models_intake import (
    ACKNOWLEDGED_DIR,
    INTAKE_ID_PATTERN,
    MARKER_NAME,
    IntakeAck,
    IntakeManifest,
    IntakeRecord,
    is_in_progress_name,
)
from iceshelf_capture.models_promote import PromoteReceipt
from iceshelf_capture.storage_walk import Directory, Scan, Section, subdir

DIGEST = re.compile(r"[0-9a-f]{64}")
_RECORD = re.compile(rf"({INTAKE_ID_PATTERN.pattern})(\.ack)?\.json")
_PROMOTION = r"pr-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{16}"
_PROMOTION_RECEIPT = re.compile(rf"({_PROMOTION})\.(promoting|promoted|quarantined)\.json")
_QUARANTINED = re.compile(rf"({_PROMOTION})-.+", re.DOTALL)


@dataclass
class Intakes:
    records: dict[str, IntakeRecord] = field(default_factory=dict)
    acks: set[str] = field(default_factory=set)


def _records(scan: Scan, directory: Directory, section: Section, intakes: Intakes) -> None:
    for name in scan.names(directory, section):
        match = _RECORD.fullmatch(name)
        if match is None:
            if name.startswith(".spdf-"):
                scan.file(directory, name, section)
                section.reasons.add("unfinished_write")
            else:
                section.gaps["unrecognized_entry"] += 1
            continue
        identifier, ack = match.groups()
        info = scan.file(directory, name, section)
        if info is None:
            continue
        model = IntakeAck if ack else IntakeRecord
        value = scan.metadata(
            directory, name, info, section, MAX_RECORD_BYTES, model.model_validate_json
        )
        if value is None:
            continue
        if value.intake_id != identifier:
            section.gaps["metadata_identity_mismatch"] += 1
        elif ack:
            intakes.acks.add(identifier)
        elif value.kind == "single" and value.files[0].name != value.spool_name:
            section.gaps["metadata_identity_mismatch"] += 1
        elif value.kind == "batch" and (
            len(value.files) > MAX_BATCH_FILES
            or any(
                item.name == MARKER_NAME or is_in_progress_name(item.name) for item in value.files
            )
        ):
            section.gaps["invalid_metadata"] += 1
        else:
            intakes.records[identifier] = value
    if intakes.records.keys() - intakes.acks:
        section.reasons.add("producer_ack_not_observed")
    if intakes.acks - intakes.records.keys():
        section.gaps["record_not_observed"] += len(intakes.acks - intakes.records.keys())


def intake(scan: Scan, root: Directory, sections: tuple[Section, ...], intakes: Intakes) -> None:
    originals, records, staging = sections
    scan.writer(root, STORE_LOCK_NAME, sections)
    with subdir(root, "intakes", (records,)) as directory:
        if directory:
            _records(scan, directory, records, intakes)
    with subdir(root, "originals", (originals,)) as directory:
        if directory:
            sizes = {}
            for name in scan.names(directory, originals):
                if not DIGEST.fullmatch(name):
                    originals.gaps["unrecognized_entry"] += 1
                    continue
                if (info := scan.file(directory, name, originals)) is not None:
                    sizes[name] = info.st_size
            referenced = set()
            for record in intakes.records.values():
                for item in record.files:
                    referenced.add(item.sha256)
                    if item.sha256 not in sizes:
                        originals.gaps["referenced_original_not_observed"] += 1
                    elif sizes[item.sha256] != item.size_bytes:
                        originals.gaps["referenced_original_size_mismatch"] += 1
                if record.marker_sha256 is not None:
                    referenced.add(record.marker_sha256)
                    if record.marker_sha256 not in sizes:
                        originals.gaps["referenced_marker_not_observed"] += 1
            if sizes.keys() - referenced:
                originals.reasons.add("record_not_observed")
    with subdir(root, "staging", (staging,)) as directory:
        if directory:
            for name in scan.names(directory, staging):
                if re.fullmatch(r"[0-9a-f]{32}\.tmp", name):
                    scan.file(directory, name, staging)
                else:
                    staging.gaps["unrecognized_entry"] += 1


def _members(scan, directory, section, expected, *, marker_counted=False):
    """Only stat declared members. An extra directory is counted as a gap and never opened."""
    names = set(scan.names(directory, section))
    if missing := expected.keys() - names:
        section.gaps["member_not_observed"] += len(missing)
    for name in sorted(names):
        if name not in expected:
            section.gaps["unrecognized_entry"] += 1
            continue
        if name == MARKER_NAME and marker_counted:
            continue
        info = scan.file(directory, name, section)
        if info is not None and expected[name] is not None and expected[name] != info.st_size:
            section.gaps["member_size_mismatch"] += 1


def _acknowledged(scan, root, section, intakes):
    directories = set(scan.names(root, section))
    for identifier in sorted(directories):
        record = intakes.records.get(identifier)
        if record is None:
            section.gaps["record_not_observed"] += 1
            continue
        if identifier not in intakes.acks:
            section.reasons.add("producer_ack_not_observed")
        with subdir(root, identifier, (section,)) as batch:
            if batch:
                expected = {item.name: item.size_bytes for item in record.files}
                if record.kind == "batch":
                    expected[MARKER_NAME] = None
                _members(scan, batch, section, expected)
    if missing := intakes.acks - directories:
        section.gaps["acknowledged_directory_not_observed"] += len(missing)


def _pending_batch(scan, root, name, section):
    with subdir(root, name, (section,)) as batch:
        if batch is None:
            return
        try:
            os.stat(MARKER_NAME, dir_fd=batch.fd, follow_symlinks=False)
        except FileNotFoundError:
            section.gaps["batch_manifest_missing"] += 1
            return
        except OSError:
            section.gaps["io_error"] += 1
            return
        info = scan.file(batch, MARKER_NAME, section)
        if info is None:
            return
        marker = scan.metadata(
            batch,
            MARKER_NAME,
            info,
            section,
            MAX_MANIFEST_BYTES,
            IntakeManifest.model_validate_json,
        )
        if marker is not None:
            if len(marker.files) > MAX_BATCH_FILES:
                section.gaps["invalid_metadata"] += 1
                return
            members = {item.name: item.size_bytes for item in marker.files}
            _members(scan, batch, section, {MARKER_NAME: None, **members}, marker_counted=True)


def spool(scan: Scan, root: Directory, sections: tuple[Section, ...], intakes: Intakes) -> None:
    pending, acknowledged = sections
    scan.writer(root, SPOOL_LOCK_NAME, sections)
    with subdir(root, ACKNOWLEDGED_DIR, (acknowledged,)) as directory:
        if directory:
            _acknowledged(scan, directory, acknowledged, intakes)
    for name in scan.names(root, pending):
        if name in (ACKNOWLEDGED_DIR, SPOOL_LOCK_NAME):
            continue
        try:
            mode = os.stat(name, dir_fd=root.fd, follow_symlinks=False).st_mode
        except FileNotFoundError:
            pending.gaps["entry_changed"] += 1
            continue
        except OSError:
            pending.gaps["io_error"] += 1
            continue
        if stat.S_ISDIR(mode):
            if is_in_progress_name(name):
                pending.gaps["in_progress_directory"] += 1
            else:
                _pending_batch(scan, root, name, pending)
        else:
            scan.file(root, name, pending)


def promotion(scan: Scan, root: Directory, sections: tuple[Section, ...]) -> None:
    quarantine, receipts = sections
    scan.writer(root, STORE_LOCK_NAME, sections)
    quarantined = {}
    pending = set()
    terminal = set()
    with subdir(root, "receipts", (receipts,)) as directory:
        if directory:
            for name in scan.names(directory, receipts):
                match = _PROMOTION_RECEIPT.fullmatch(name)
                if match is None:
                    receipts.gaps["unrecognized_entry"] += 1
                    continue
                info = scan.file(directory, name, receipts)
                if info is None:
                    continue
                value = scan.metadata(
                    directory,
                    name,
                    info,
                    receipts,
                    MAX_RECORD_BYTES,
                    PromoteReceipt.model_validate_json,
                )
                if value is None:
                    continue
                if (value.id, value.state) != match.groups():
                    receipts.gaps["metadata_identity_mismatch"] += 1
                elif value.state == "promoting":
                    pending.add(value.id)
                else:
                    terminal.add(value.id)
                    if value.state == "quarantined":
                        quarantined[value.id] = value
    if pending - terminal:
        receipts.reasons.add("handover_unresolved")
    with subdir(root, "quarantine", (quarantine,)) as directory:
        if directory:
            for name in scan.names(directory, quarantine):
                match = _QUARANTINED.fullmatch(name)
                if match is None:
                    quarantine.gaps["unrecognized_entry"] += 1
                    continue
                info = scan.file(directory, name, quarantine)
                receipt = quarantined.get(match[1])
                if receipt is None:
                    quarantine.reasons.add("quarantine_receipt_not_observed")
                elif info is not None and (
                    receipt.location != "quarantine/" + display_name(name)
                    or receipt.size_bytes != info.st_size
                ):
                    quarantine.gaps["quarantine_receipt_mismatch"] += 1
