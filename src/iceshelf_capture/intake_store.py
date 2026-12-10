"""Local intake store: locks, staging cleanup, content-addressed originals, records, and acks.

STORE/lock, STORE/staging/*.tmp, STORE/originals/<sha256>, STORE/intakes/<id>.json (record),
STORE/intakes/<id>.ack.json (acknowledgement). Writers hold the store lock and the spool lock.
"""

import fcntl
import hashlib
import os
import re
import secrets
import stat
from collections.abc import Generator
from contextlib import AbstractContextManager, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import ValidationError

from iceshelf_capture import __version__
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.models_intake import (
    ACKNOWLEDGED_DIR,
    INTAKE_ID_PATTERN,
    IntakeAck,
    IntakeFile,
    IntakeRecord,
    IntakeStatus,
)
from iceshelf_capture.publication import write_new_json

STORE_LOCK_NAME = "lock"
# Persisted name: kept across the rename to iceshelf-capture (ADR 0006, decision 2).
SPOOL_LOCK_NAME = ".spcap-ingest.lock"
MAX_RECORD_BYTES = 1024 * 1024
_ENTRY = re.compile(rf"({INTAKE_ID_PATTERN.pattern})(\.ack)?\.json")
_DIRECTORIES = ("staging", "originals", "intakes")


@contextmanager
def exclusive_lock(path: Path, message: str) -> Generator[None]:
    """Hold an exclusive flock on a regular lock file; fail fast. The kernel drops it on exit."""
    descriptor = os.open(
        path, os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, 0o600
    )
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise CaptureError("Lock path must be a regular file.")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise CaptureError(message) from None
        yield
    finally:
        os.close(descriptor)


def resolve_roots(spool: Path, store: Path) -> tuple[Path, Path]:
    """Resolve both roots and require them to be distinct and not nested in each other."""
    try:
        spool_path = spool.resolve(strict=True)
        store_path = store.resolve()
    except (OSError, RuntimeError):
        raise CaptureError("The spool must be an existing directory.") from None
    if not spool_path.is_dir():
        raise CaptureError("The spool must be an existing directory.")
    if (
        store_path == spool_path
        or store_path in spool_path.parents
        or spool_path in store_path.parents
    ):
        raise CaptureError("The store and the spool must be distinct and not contain each other.")
    return spool_path, store_path


def _make_directory(path: Path, mode: int) -> None:
    """Create a directory with the exact mode (umask-proof); never touch an existing one.

    A setgid bit inherited from the parent is kept, so a host-set reader group reaches the
    files below it.
    """
    try:
        path.mkdir(mode=mode)
    except FileExistsError:
        return
    path.chmod(mode | (path.stat().st_mode & stat.S_ISGID))


def fsync_directory(path: Path | int) -> None:
    descriptor = path if isinstance(path, int) else os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        if not isinstance(path, int):
            os.close(descriptor)


def hash_file(name: str | Path, *, dir_fd: int | None = None, limit: int) -> tuple[str, int]:
    """Bounded streaming SHA-256 of a regular file (no symlink, no blocking open)."""
    descriptor = os.open(
        name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dir_fd
    )
    try:
        return hash_descriptor(descriptor, limit=limit)
    finally:
        os.close(descriptor)


def hash_descriptor(descriptor: int, *, limit: int) -> tuple[str, int]:
    """Bounded streaming SHA-256 of an open regular file, from its current offset."""
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        raise CaptureError("Expected a regular file.")
    digest = hashlib.sha256()
    total = 0
    while chunk := os.read(descriptor, 1024 * 1024):
        total += len(chunk)
        if total > limit:
            raise CaptureError("A file exceeds its size limit.")
        digest.update(chunk)
    return digest.hexdigest(), total


def utc_now() -> datetime:
    return datetime.now(UTC)


def timestamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def new_intake_id() -> str:
    return f"in-{utc_now():%Y%m%dT%H%M%SZ}-{secrets.token_hex(8)}"


class IntakeStore:
    def __init__(self, root: Path, *, group_read: bool = False):
        self.root = root
        # Group-readable content: 0750 directories and 0640 files; the lock stays 0600.
        self.dir_mode = 0o750 if group_read else 0o700
        self.file_mode = 0o640 if group_read else None  # None: the creation default (0600)
        self.staging, self.originals, self.intakes = (root / name for name in _DIRECTORIES)

    @classmethod
    def create(cls, root: Path, *, group_read: bool = False) -> "IntakeStore":
        """Create the store (mode 0700, or 0750 with ``group_read``) when missing; validate it.

        With ``group_read`` the root, ``originals/``, and ``intakes/`` get 0750 and every file
        that is readable store content gets 0640. ``staging/`` and the lock stay private.
        Only directories created here are changed; existing ones keep their mode.
        """
        store = cls(root, group_read=group_read)
        _make_directory(root, store.dir_mode)
        _make_directory(store.staging, 0o700)
        _make_directory(store.originals, store.dir_mode)
        _make_directory(store.intakes, store.dir_mode)
        return store.checked()

    @classmethod
    def open_existing(cls, root: Path) -> "IntakeStore":
        """Open without creating anything (read-only listing)."""
        return cls(root).checked()

    def checked(self) -> "IntakeStore":
        try:
            infos = [p.lstat() for p in (self.root, self.staging, self.originals, self.intakes)]
        except FileNotFoundError:
            raise CaptureError("The intake store does not exist or is incomplete.") from None
        if not all(stat.S_ISDIR(info.st_mode) for info in infos):
            raise CaptureError("The intake store layout is invalid.")
        return self

    def lock(self) -> AbstractContextManager[None]:
        return exclusive_lock(self.root / STORE_LOCK_NAME, "Another ingester holds this store.")

    # -- staging and originals -------------------------------------------------------------

    def cleanup(self) -> None:
        """Remove crash leftovers: staged copies and unfinished record temporaries."""
        for directory, is_leftover in (
            (self.staging, lambda name: name.endswith(".tmp")),
            (self.intakes, lambda name: name.startswith(".spdf-")),
        ):
            for entry in os.scandir(directory):
                if is_leftover(entry.name) and entry.is_file(follow_symlinks=False):
                    os.unlink(entry.path)

    def publish_original(self, staged: Path, sha256: str, size_bytes: int) -> None:
        """Hard-link a staged copy as originals/<sha256>; verify an existing one by re-hashing."""
        destination = self.originals / sha256
        try:
            os.link(staged, destination)
        except FileExistsError:
            try:
                same = hash_file(destination, limit=size_bytes) == (sha256, size_bytes)
            except (OSError, CaptureError):
                same = False
            if not same:
                raise CaptureError("An existing original does not match its hash.") from None
        fsync_directory(self.originals)

    # -- records and acknowledgements ------------------------------------------------------

    def _scan(self) -> tuple[list[str], set[str]]:
        records, acks = [], set()
        for name in os.listdir(self.intakes):
            match = _ENTRY.fullmatch(name)
            if match:
                if match.group(2):
                    acks.add(match.group(1))
                else:
                    records.append(match.group(1))
        return sorted(records), acks

    def _load(self, path: Path, model):
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
            with os.fdopen(descriptor, "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise CaptureError("The intake store contains an invalid record.")
                data = stream.read(MAX_RECORD_BYTES + 1)
            if len(data) > MAX_RECORD_BYTES:
                raise CaptureError("The intake store contains an invalid record.")
            value = model.model_validate_json(data)
        except ValidationError:
            raise CaptureError("The intake store contains an invalid record.") from None
        return value

    def record(self, intake_id: str) -> IntakeRecord:
        record = self._load(self.intakes / f"{intake_id}.json", IntakeRecord)
        if record.intake_id != intake_id:
            raise CaptureError("The intake store contains an invalid record.")
        return record

    def ack(self, intake_id: str) -> IntakeAck:
        ack = self._load(self.intakes / f"{intake_id}.ack.json", IntakeAck)
        if ack.intake_id != intake_id:
            raise CaptureError("The intake store contains an invalid record.")
        return ack

    def unacknowledged_ids(self) -> tuple[str, ...]:
        records, acks = self._scan()
        if acks - set(records):
            raise CaptureError("The intake store is inconsistent: an ack has no record.")
        return tuple(i for i in records if i not in acks)

    def unacknowledged(self) -> list[IntakeRecord]:
        return [self.record(i) for i in self.unacknowledged_ids()]

    def publish_record(self, record: IntakeRecord) -> None:
        write_new_json(
            self.intakes / f"{record.intake_id}.json",
            record.model_dump(mode="json"),
            mode=self.file_mode,
        )
        fsync_directory(self.intakes)

    def publish_ack(self, intake_id: str) -> IntakeAck:
        ack = IntakeAck(
            intake_id=intake_id,
            acknowledged_at=timestamp(utc_now()),
            location=f"{ACKNOWLEDGED_DIR}/{intake_id}",
        )
        write_new_json(
            self.intakes / f"{intake_id}.ack.json",
            ack.model_dump(mode="json"),
            mode=self.file_mode,
        )
        fsync_directory(self.intakes)
        return ack

    def new_record(
        self,
        kind: Literal["single", "batch"],
        spool_name: str,
        marker_sha256: str | None,
        files: list[IntakeFile],
    ) -> IntakeRecord:
        return IntakeRecord(
            intake_id=new_intake_id(),
            kind=kind,
            spool_name=spool_name,
            marker_sha256=marker_sha256,
            files=tuple(files),
            secured_at=timestamp(utc_now()),
            smartpaper_capture=__version__,
        )

    def list_all(self) -> tuple[IntakeStatus, ...]:
        records, acks = self._scan()
        if acks - set(records):
            raise CaptureError("The intake store is inconsistent: an ack has no record.")
        result = []
        for intake_id in records:
            record = self.record(intake_id)
            ack = self.ack(intake_id) if intake_id in acks else None
            result.append(
                IntakeStatus(
                    intake_id=intake_id,
                    state="secured" if ack is None else "acknowledged",
                    kind=record.kind,
                    spool_name=record.spool_name,
                    secured_at=record.secured_at,
                    acknowledged_at=None if ack is None else ack.acknowledged_at,
                    files=record.files,
                )
            )
        return tuple(result)


def list_intakes(store: Path) -> tuple[IntakeStatus, ...]:
    """List every intake in lexical intake_id order without creating or locking anything.

    ``intake_id`` carries one-second UTC precision plus random hex, so lexical order is not a
    guaranteed chronological or delivery order.
    """
    return IntakeStore.open_existing(store.resolve()).list_all()
