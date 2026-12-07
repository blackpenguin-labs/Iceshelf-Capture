"""Bounded, descriptor-relative measurements for the Linux storage inventory."""

import errno
import os
import stat
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import BaseModel, ValidationError

from iceshelf_capture.intake_snapshot import identity_of

DEFAULT_ENTRY_LIMIT = 10_000
METADATA_LIMIT = 16 * 1024 * 1024
_DIRECTORY = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_PATH = os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC


def _mount(fd: int) -> int:
    # st_dev alone cannot distinguish a bind mount of a directory on the same filesystem.
    try:
        with open(f"/proc/self/fdinfo/{fd}", "rb") as info:
            for line in info:
                if line.startswith(b"mnt_id:"):
                    return int(line.split()[1])
    except FileNotFoundError:
        pass
    raise OSError(errno.ENOTSUP, "Mount identity unavailable")


def _readonly(name: str, parent: int, flags: int) -> int:
    try:
        return os.open(name, flags | os.O_NOATIME, dir_fd=parent)
    except PermissionError:
        # A group reader can still observe a read-only/noatime mount without updating atime.
        if not os.fstatvfs(parent).f_flag & (os.ST_RDONLY | os.ST_NOATIME):
            raise
        return os.open(name, flags, dir_fd=parent)


@dataclass(frozen=True)
class Directory:
    fd: int
    mount: int


@dataclass
class Section:
    requested: bool = False
    observed: bool = False
    files: int = 0
    bytes: int = 0
    youngest: int | None = None
    oldest: int | None = None
    reasons: set[str] = field(default_factory=set)
    gaps: Counter[str] = field(default_factory=Counter)

    def report(self, *, external: bool = False) -> dict:
        if external:
            coverage = "external"
        elif not self.requested:
            coverage = "not_requested"
        elif not self.observed:
            coverage = "unavailable"
        else:
            coverage = "partial" if self.gaps else "observed"
        return {
            "coverage": coverage,
            "files": self.files if self.observed else None,
            "bytes": self.bytes if self.observed else None,
            "youngest_age_seconds": self.youngest,
            "oldest_age_seconds": self.oldest,
            "blocked_files": self.files if self.observed else None,
            "eligible_files": 0,
            "eligible_bytes": 0,
            "blocked_reasons": sorted(self.reasons),
            "observation_gaps": dict(sorted(self.gaps.items())),
        }


def gap(sections: tuple[Section, ...], reason: str) -> None:
    for section in sections:
        section.gaps[reason] += 1


def _error(exc: OSError, *, missing: str) -> str:
    if exc.errno == errno.ENOENT:
        return missing
    if exc.errno in (errno.EACCES, errno.EPERM):
        return "permission_denied"
    if exc.errno == errno.ENOTSUP:
        return "mount_identity_unavailable"
    if exc.errno in (errno.ENOTDIR, errno.ELOOP, errno.EINVAL):
        return "unsafe_entry"
    return "io_error"


@contextmanager
def root(path: Path, sections: tuple[Section, ...]) -> Iterator[Directory | None]:
    """Reject symlinks at every component, including ancestors of a supplied root."""
    fd = None
    for section in sections:
        section.requested = True
    try:
        path = path.absolute()
        if ".." in path.parts:
            raise OSError(errno.EINVAL, "Parent traversal")
        fd = os.open(path.anchor, _PATH | os.O_DIRECTORY)
        for part in path.parts[1:]:
            child = os.open(part, _PATH | os.O_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        directory = Directory(fd, _mount(fd))
    except OSError as exc:
        gap(sections, _error(exc, missing="root_missing"))
        directory = None
    try:
        before = os.fstat(fd) if directory is not None else None
        yield directory
        if before is not None and identity_of(before) != identity_of(os.fstat(fd)):
            gap(sections, "directory_changed")
    finally:
        if fd is not None:
            os.close(fd)


@contextmanager
def subdir(
    parent: Directory, name: str, sections: tuple[Section, ...]
) -> Iterator[Directory | None]:
    fd = None
    try:
        fd = os.open(name, _PATH | os.O_DIRECTORY, dir_fd=parent.fd)
        directory = Directory(fd, _mount(fd))
        if directory.mount != parent.mount:
            gap(sections, "mount_boundary")
            directory = None
    except OSError as exc:
        gap(sections, _error(exc, missing="directory_missing"))
        directory = None
    try:
        before = os.fstat(fd) if directory is not None else None
        yield directory
        if before is not None:
            try:
                current = os.stat(name, dir_fd=parent.fd, follow_symlinks=False)
                if identity_of(before) != identity_of(current):
                    gap(sections, "directory_changed")
            except OSError:
                gap(sections, "directory_changed")
    finally:
        if fd is not None:
            os.close(fd)


def _active_writers() -> set[tuple[int, int]]:
    """Positive local flock evidence only. Other PID namespaces and host leases may be invisible."""
    try:
        with open("/proc/locks", "rb") as locks:
            lines = locks.read(1024 * 1024).split(b"\n")[:-1]
    except OSError:
        return set()
    writers = set()
    for line in lines:
        fields = line.split()
        if len(fields) >= 6 and fields[1:4] == [b"FLOCK", b"ADVISORY", b"WRITE"]:
            major, minor, inode = fields[5].split(b":")
            writers.add((os.makedev(int(major, 16), int(minor, 16)), int(inode)))
    return writers


class Scan:
    def __init__(self, now_ns: int, entry_limit: int):
        self.now_ns = now_ns
        self.entries_left = entry_limit
        self.metadata_left = METADATA_LIMIT
        self.seen_files: set[tuple[int, int]] = set()
        self.writers = _active_writers()

    def writer(self, directory: Directory, name: str, sections: tuple[Section, ...]) -> None:
        # Neither a materialized lock file nor an absent /proc entry proves an idle host.
        try:
            info = os.stat(name, dir_fd=directory.fd, follow_symlinks=False)
        except FileNotFoundError:
            return
        except OSError as exc:
            gap(sections, _error(exc, missing="entry_changed"))
            return
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            gap(sections, "unsafe_lock")
        elif (info.st_dev, info.st_ino) in self.writers:
            for section in sections:
                section.reasons.add("active_writer")

    def names(self, directory: Directory, *sections: Section) -> list[str]:
        names = []
        try:
            fd = _readonly(".", directory.fd, _DIRECTORY)
            try:
                with os.scandir(fd) as entries:
                    for entry in entries:
                        if self.entries_left == 0:
                            gap(sections, "entry_limit")
                            break
                        self.entries_left -= 1
                        names.append(entry.name)
                for section in sections:
                    section.observed = True
            finally:
                os.close(fd)
        except OSError as exc:
            gap(sections, _error(exc, missing="entry_changed"))
        return sorted(names)

    def file(self, directory: Directory, name: str, section: Section) -> os.stat_result | None:
        try:
            fd = os.open(name, _PATH, dir_fd=directory.fd)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    section.gaps["unsafe_entry"] += 1
                    return None
                if info.st_nlink != 1:
                    section.gaps["multiple_links"] += 1
                    return None
                if _mount(fd) != directory.mount:
                    section.gaps["mount_boundary"] += 1
                    return None
            finally:
                os.close(fd)
        except OSError as exc:
            section.gaps[_error(exc, missing="entry_changed")] += 1
            return None
        key = info.st_dev, info.st_ino
        if key in self.seen_files:
            section.gaps["duplicate_entry"] += 1
            return None
        self.seen_files.add(key)
        section.files += 1
        section.bytes += info.st_size
        age = (self.now_ns - info.st_mtime_ns) // 1_000_000_000
        if age < 0:
            section.gaps["future_mtime"] += 1
        else:
            section.youngest = age if section.youngest is None else min(section.youngest, age)
            section.oldest = age if section.oldest is None else max(section.oldest, age)
        return info

    def metadata[T: BaseModel](
        self,
        directory: Directory,
        name: str,
        info: os.stat_result,
        section: Section,
        limit: int,
        validate: Callable[[bytes], T],
    ) -> T | None:
        """Read a known control file only, checking the measured inode before and after."""
        if info.st_size > limit or info.st_size + 1 > self.metadata_left:
            section.gaps["metadata_limit"] += 1
            return None
        self.metadata_left -= info.st_size + 1
        try:
            pinned = os.open(name, _PATH, dir_fd=directory.fd)
            try:
                held = os.fstat(pinned)
                if _mount(pinned) != directory.mount or identity_of(held) != identity_of(info):
                    section.gaps["entry_changed"] += 1
                    return None
                # Reopen the verified inode. A name swap cannot open a device or alias here.
                fd = _readonly(f"/proc/self/fd/{pinned}", directory.fd, os.O_RDONLY | os.O_NONBLOCK)
                with os.fdopen(fd, "rb") as stream:
                    data = stream.read(info.st_size + 1)
            finally:
                os.close(pinned)
            current = os.stat(name, dir_fd=directory.fd, follow_symlinks=False)
            if len(data) != info.st_size or identity_of(current) != identity_of(info):
                section.gaps["entry_changed"] += 1
                return None
            value = validate(data)
            if "schema_version" not in value.model_fields_set:
                section.gaps["invalid_metadata"] += 1
                return None
            return value
        except ValidationError:
            section.gaps["invalid_metadata"] += 1
        except OSError as exc:
            section.gaps[_error(exc, missing="entry_changed")] += 1
        return None
