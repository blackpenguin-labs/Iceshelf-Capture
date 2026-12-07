"""Snapshots of a host's work directory for the recovery tests (#188)."""

import hashlib
import stat
from pathlib import Path


def snapshot(root: Path) -> dict[str, tuple]:
    """Everything below ``root`` as it is: for "this start changed nothing".

    Every entry is recorded by its own type, inode, and modification time, without following
    a symlink: a symlink also by its target, a regular file also by its content. Anything
    else, such as a FIFO, is never opened. A rewrite with the same bytes, a replaced entry,
    or a created directory is therefore a change as well.
    """
    entries = {}
    for path in sorted(root.rglob("*")):
        status = path.lstat()
        identity = (status.st_ino, status.st_mtime_ns)
        if stat.S_ISLNK(status.st_mode):
            entry = ("link", str(path.readlink()), *identity)
        elif stat.S_ISDIR(status.st_mode):
            entry = ("directory", "", *identity)
        elif stat.S_ISREG(status.st_mode):
            entry = ("file", hashlib.sha256(path.read_bytes()).hexdigest(), *identity)
        else:
            entry = ("other", stat.S_IFMT(status.st_mode), *identity)
        entries[str(path.relative_to(root))] = entry
    return entries


def contents(root: Path) -> dict[str, tuple]:
    """Names, types, and bytes only: for "what was lost came back with the same bytes"."""
    return {name: entry[:2] for name, entry in snapshot(root).items()}
