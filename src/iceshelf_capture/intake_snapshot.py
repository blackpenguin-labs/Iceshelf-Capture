"""Stable, hash-verified snapshots of spool files (stat re-check; sources are never modified)."""

import errno
import hashlib
import os
import secrets
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from iceshelf_capture.models_intake import BlockedReason, MediaType, WaitingReason

CHUNK_BYTES = 1024 * 1024
HEAD_BYTES = 1024
Identity = tuple[int, int, int, int, int]
_NOT_A_FILE = {errno.ELOOP, errno.ENXIO, errno.EISDIR, errno.ENOTDIR, errno.EOPNOTSUPP}


class Deferral(Exception):
    """A delivery is not secured this round. The reason is a fixed code, never exception text."""

    state: Literal["waiting", "blocked"]
    reason: WaitingReason | BlockedReason


class Waiting(Deferral):
    state = "waiting"

    def __init__(self, reason: WaitingReason):
        super().__init__(f"waiting: {reason}")
        self.reason = reason


class Blocked(Deferral):
    state = "blocked"

    def __init__(self, reason: BlockedReason):
        super().__init__(f"blocked: {reason}")
        self.reason = reason


def identity_of(info: os.stat_result) -> Identity:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def sniff_media_type(head: bytes) -> MediaType:
    """Magic bytes only; intake never parses documents."""
    if b"%PDF-" in head[:HEAD_BYTES]:
        return "application/pdf"
    if head[:4] in {b"II*\0", b"MM\0*", b"II+\0", b"MM\0+"}:
        return "image/tiff"
    if head[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    return "application/octet-stream"


@dataclass
class Source:
    name: str
    fd: int
    identity: Identity


@dataclass(frozen=True)
class Snapshot:
    name: str
    staged: Path
    sha256: str
    size_bytes: int
    media_type: MediaType


class SnapshotSet:
    """Open sources, copy them into staging, and re-check that none of them changed.

    ``close`` closes the descriptors and removes the staged copies; originals are published
    by hard link before that, so removing the staged name is always safe.
    """

    def __init__(
        self,
        dir_fd: int,
        staging: Path,
        *,
        min_age_ns: int,
        now_ns: int,
        file_mode: int | None = None,
    ):
        self.dir_fd = dir_fd
        self.staging = staging
        self.min_age_ns = min_age_ns
        self.now_ns = now_ns
        self.file_mode = file_mode
        self.sources: list[Source] = []
        self._staged: list[Path] = []

    def __enter__(self) -> "SnapshotSet":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    def close(self) -> None:
        for source in self.sources:
            os.close(source.fd)
        self.sources.clear()
        for path in self._staged:
            path.unlink(missing_ok=True)
        self._staged.clear()

    def open(self, name: str, limit: int) -> Source:
        """Open a regular file without following links; apply settling and size checks."""
        try:
            descriptor = os.open(
                name,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                dir_fd=self.dir_fd,
            )
        except FileNotFoundError:
            raise Waiting("vanished") from None
        except PermissionError:
            raise Blocked("unreadable") from None
        except OSError as exc:
            if exc.errno in _NOT_A_FILE:
                raise Blocked("unsafe_entry") from None
            raise
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode):
                raise Blocked("unsafe_entry")
            age_ns = self.now_ns - max(info.st_mtime_ns, info.st_ctime_ns)
            if self.min_age_ns > 0 and age_ns < self.min_age_ns:
                raise Waiting("settling")
            if info.st_size > limit:
                raise Blocked("too_large")
        except BaseException:
            os.close(descriptor)
            raise
        source = Source(name, descriptor, identity_of(info))
        self.sources.append(source)
        return source

    def copy(self, source: Source) -> Snapshot:
        """Copy the bytes into STORE/staging while hashing; fsync before returning."""
        path = self.staging / f"{secrets.token_hex(16)}.tmp"
        output = os.open(
            path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600
        )
        self._staged.append(path)
        if self.file_mode is not None:
            os.fchmod(output, self.file_mode)  # exact mode, independent of the umask
        expected = source.identity[2]
        digest = hashlib.sha256()
        head = b""
        total = 0
        try:
            while chunk := os.read(source.fd, CHUNK_BYTES):
                total += len(chunk)
                if total > expected:
                    raise Waiting("unstable")
                if len(head) < HEAD_BYTES:
                    head += chunk[: HEAD_BYTES - len(head)]
                digest.update(chunk)
                view = memoryview(chunk)
                while view:
                    view = view[os.write(output, view) :]
            os.fsync(output)
        finally:
            os.close(output)
        if total != expected:
            raise Waiting("unstable")
        return Snapshot(source.name, path, digest.hexdigest(), total, sniff_media_type(head))

    def verify(self) -> None:
        """Every source must still be the same inode with the same size, mtime, and ctime."""
        for source in self.sources:
            try:
                path_info = os.stat(source.name, dir_fd=self.dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                raise Waiting("vanished") from None
            if identity_of(os.fstat(source.fd)) != source.identity:
                raise Waiting("unstable")
            if identity_of(path_info) != source.identity:
                raise Waiting("unstable")
