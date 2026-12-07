"""Spool classification, intake/1 manifest validation, and complete-delivery snapshots."""

import errno
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import ValidationError

from iceshelf_capture.batch_planning import MAX_INPUTS
from iceshelf_capture.intake_snapshot import (
    Blocked,
    Deferral,
    Snapshot,
    SnapshotSet,
    Waiting,
)
from iceshelf_capture.models_intake import (
    ACKNOWLEDGED_DIR,
    MARKER_NAME,
    BlockedReason,
    IntakeManifest,
    is_in_progress_name,
    is_valid_utf8_name,
)
from iceshelf_capture.pdf_io import MAX_INPUT_BYTES

# Module-level so tests can lower them; MAX_FILE_BYTES and MAX_BATCH_FILES reuse the existing
# input limit and the plan/3 maximum input count.
MAX_FILE_BYTES = MAX_INPUT_BYTES
MAX_BATCH_FILES = MAX_INPUTS
MAX_BATCH_BYTES = 1024 * 1024 * 1024
MAX_MANIFEST_BYTES = 1024 * 1024


@dataclass(frozen=True)
class SpoolEntry:
    name: str
    state: Literal["single", "batch", "blocked"]
    reason: BlockedReason | None = None


def display_name(name: str) -> str:
    """A printable form of a directory entry name (undecodable bytes stay visible)."""
    return name.encode("utf-8", "backslashreplace").decode("utf-8")


def list_directory(directory: int) -> list[str]:
    """Rewind a held descriptor before listing entries created since its last use."""
    os.lseek(directory, 0, os.SEEK_SET)
    return os.listdir(directory)


def classify_spool(spool_fd: int) -> list[SpoolEntry]:
    """Classify the spool top level. Sorting is for deterministic reports only."""
    entries = []
    for name in sorted(list_directory(spool_fd), key=os.fsencode):
        if name == ACKNOWLEDGED_DIR or is_in_progress_name(name):
            continue
        if not is_valid_utf8_name(name):
            entries.append(SpoolEntry(name, "blocked", "invalid_name"))
            continue
        try:
            mode = os.stat(name, dir_fd=spool_fd, follow_symlinks=False).st_mode
        except FileNotFoundError:
            continue
        if stat.S_ISREG(mode):
            entries.append(SpoolEntry(name, "single"))
        elif stat.S_ISDIR(mode):
            entries.append(SpoolEntry(name, "batch"))
        else:
            entries.append(SpoolEntry(name, "blocked", "unsafe_entry"))
    return entries


def parse_manifest(data: bytes) -> IntakeManifest:
    try:
        manifest = IntakeManifest.model_validate_json(data)
    except ValidationError:
        raise Blocked("invalid_manifest") from None
    if len(manifest.files) > MAX_BATCH_FILES:
        raise Blocked("too_large")
    return manifest


def check_listing(listing: list[str], names: list[str]) -> None:
    """Compare a batch directory with its manifest (unexpected > incomplete > in-progress)."""
    expected = {MARKER_NAME, *names}
    extra = [name for name in listing if name not in expected]
    if any(not is_in_progress_name(name) for name in extra):
        raise Blocked("unexpected_entry")
    if not expected.issubset(listing):
        raise Waiting("incomplete")
    if extra:
        raise Waiting("in_progress")


@dataclass
class Delivery:
    """A complete, verified snapshot of one single file or one batch, ready to be secured."""

    kind: Literal["single", "batch"]
    spool_name: str
    snapshots: SnapshotSet
    files: list[Snapshot]
    marker: Snapshot | None
    batch_fd: int | None = None
    names: tuple[str, ...] = ()

    def verify_contents(self) -> None:
        """Sources unchanged and, for a batch, exactly the marker plus the listed files."""
        self.snapshots.verify()
        if self.batch_fd is not None and set(list_directory(self.batch_fd)) != {
            MARKER_NAME,
            *self.names,
        }:
            raise Blocked("ack_conflict")

    def verify_for_ack(self, spool_fd: int) -> None:
        """Before moving the source: it must still be exactly what was snapshotted."""
        self.verify_contents()
        if self.batch_fd is None:
            return
        try:
            current = os.stat(self.spool_name, dir_fd=spool_fd, follow_symlinks=False)
        except FileNotFoundError:
            raise Waiting("vanished") from None
        held = os.fstat(self.batch_fd)
        if (current.st_dev, current.st_ino) != (held.st_dev, held.st_ino):
            raise Blocked("ack_conflict")


@contextmanager
def open_delivery(
    spool_fd: int,
    entry: SpoolEntry,
    staging: Path,
    *,
    min_age_ns: int,
    now_ns: int,
    file_mode: int | None = None,
) -> Iterator[Delivery]:
    """Snapshot a complete delivery or raise Deferral; staged copies are removed on exit."""
    if entry.state == "single":
        with SnapshotSet(
            spool_fd, staging, min_age_ns=min_age_ns, now_ns=now_ns, file_mode=file_mode
        ) as snapshots:
            source = snapshots.open(entry.name, MAX_FILE_BYTES)
            snapshot = snapshots.copy(source)
            snapshots.verify()
            yield Delivery("single", entry.name, snapshots, [snapshot], None)
        return
    try:
        batch_fd = os.open(
            entry.name,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
            dir_fd=spool_fd,
        )
    except FileNotFoundError:
        raise Waiting("vanished") from None
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
            raise Blocked("unsafe_entry") from None
        raise
    try:
        with SnapshotSet(
            batch_fd, staging, min_age_ns=min_age_ns, now_ns=now_ns, file_mode=file_mode
        ) as snapshots:
            yield _snapshot_batch(snapshots, batch_fd, entry.name)
    finally:
        os.close(batch_fd)


def _snapshot_batch(snapshots: SnapshotSet, batch_fd: int, spool_name: str) -> Delivery:
    if MARKER_NAME not in list_directory(batch_fd):
        raise Waiting("incomplete")
    try:
        marker_source = snapshots.open(MARKER_NAME, MAX_MANIFEST_BYTES)
    except Deferral as exc:
        if exc.reason == "too_large":
            raise Blocked("invalid_manifest") from None
        raise
    marker = snapshots.copy(marker_source)
    manifest = parse_manifest(marker.staged.read_bytes())
    names = [item.name for item in manifest.files]
    check_listing(list_directory(batch_fd), names)
    total = 0
    sources = []
    for name in names:
        source = snapshots.open(name, MAX_FILE_BYTES)
        total += source.identity[2]
        if total > MAX_BATCH_BYTES:
            raise Blocked("too_large")
        sources.append(source)
    files = [snapshots.copy(source) for source in sources]
    snapshots.verify()
    # A second look: nothing may have been added or removed while the files were copied.
    check_listing(list_directory(batch_fd), names)
    for item, snapshot in zip(manifest.files, files, strict=True):
        if (item.size_bytes is not None and item.size_bytes != snapshot.size_bytes) or (
            item.sha256 is not None and item.sha256 != snapshot.sha256
        ):
            raise Blocked("manifest_mismatch")
    return Delivery("batch", spool_name, snapshots, files, marker, batch_fd, tuple(names))
