"""Bounded reads of operator-supplied control files (#179).

Control inputs (plans, layouts, profiles, boundary evidence, observation sets) are read through
one held descriptor so that a FIFO cannot block the process and a device or directory can never
be parsed as JSON.
"""

import os
import stat
from pathlib import Path

from iceshelf_capture.errors import CaptureError

NOT_REGULAR = "Control file must be a regular file, not a FIFO, device, or directory."


def read_control_file(path: Path, limit: int) -> bytes:
    """Read at most ``limit + 1`` bytes of a regular control file.

    O_NONBLOCK keeps the open from blocking on a FIFO; the fstat of the held descriptor rejects
    every non-regular input before any read, so the check and the read concern the same file.
    Symlinks are followed: a link to a regular file works, a link to a FIFO is rejected.
    The caller compares the returned length against its own limit, so an oversized file is
    visible by one extra byte. The descriptor is closed on every path, including the rejection,
    and open failures stay ordinary OS errors.
    """
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise CaptureError(NOT_REGULAR)
        data = _read_bounded(descriptor, limit)
    finally:
        os.close(descriptor)
    return data


def _read_bounded(descriptor: int, limit: int) -> bytes:
    """Accumulate short reads until EOF or until the bound is exceeded by one byte.

    A raw ``read(n)`` may return fewer bytes than requested, so a short first read must not hide
    an oversized control file from the caller's size check.
    """
    bound = limit + 1
    chunks: list[bytes] = []
    held = 0
    while held < bound:
        chunk = os.read(descriptor, bound - held)
        if not chunk:
            break
        chunks.append(chunk)
        held += len(chunk)
    return b"".join(chunks)
