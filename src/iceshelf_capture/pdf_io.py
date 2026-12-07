"""Bounded read-only snapshots and process-isolated inventories (no native imports)."""

import hashlib
import os
import stat
from collections.abc import Iterator
from pathlib import Path

from iceshelf_capture import limits
from iceshelf_capture.errors import CaptureError, IsolationError
from iceshelf_capture.limits import IsolationMode
from iceshelf_capture.models import Inventory
from iceshelf_capture.models_features import DocumentFeaturesV4

MAX_INPUT_BYTES = 128 * 1024 * 1024
MAX_PAGES = 1000


def _size_error() -> CaptureError:
    return CaptureError(
        "Input must contain 1–134217728 bytes (128 MiB maximum).", code="INPUT_REJECTED"
    )


def _source_chunks(path: Path, chunk_size: int) -> Iterator[bytes]:
    """Read up to the input limit and probe one more byte, from one held regular file.

    O_NONBLOCK keeps opening a FIFO from blocking. Symlinks to regular files are allowed.
    fstat rejects a known oversize input before reading. Counting actual bytes covers short
    reads and growth after fstat. Open and read failures retain their ordinary OS errors.
    """
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise CaptureError(
                "Input must be a regular file, not a FIFO, device, or directory.",
                code="INPUT_REJECTED",
            )
        if info.st_size > MAX_INPUT_BYTES:
            raise _size_error()
        size = 0
        while chunk := os.read(descriptor, min(chunk_size, MAX_INPUT_BYTES + 1 - size)):
            size += len(chunk)
            if size > MAX_INPUT_BYTES:
                raise _size_error()
            yield chunk
        if not size:
            raise _size_error()
    finally:
        os.close(descriptor)


def _snapshot(path: Path) -> bytes:
    return b"".join(_source_chunks(path, MAX_INPUT_BYTES + 1))


def source_sha256(path: Path) -> str:
    """Hash a regular source within Capture's input bounds, without parsing or retaining it."""
    digest = hashlib.sha256()
    for chunk in _source_chunks(path, 1024 * 1024):
        digest.update(chunk)
    return digest.hexdigest()


def inspect_pdf(path: Path, *, isolation: IsolationMode | None = None) -> Inventory:
    from iceshelf_capture.worker_runner import inventory_snapshot

    mode = limits.DEFAULT_MODE if isolation is None else isolation
    return inventory_snapshot(_snapshot(path), mode=mode)


def inspect_features(path: Path, *, isolation: IsolationMode | None = None) -> DocumentFeaturesV4:
    """Read source-bound feature observations in the same isolated worker as inspection."""
    from iceshelf_capture.worker_runner import inventory_snapshot_result

    mode = limits.DEFAULT_MODE if isolation is None else isolation
    result = inventory_snapshot_result(_snapshot(path), mode=mode)
    if result.features is None:
        raise IsolationError("WORKER_PROTOCOL")
    return result.features
