"""Append-only run journal and single-writer lock for resumable Apply (journal/1, S1b.3).

The journal is evidence for resume, never a success signal: COMPLETE stays the only success
boundary. Every record is written as one JSON line and fsynced before the run continues.
"""

import errno
import fcntl
import os
import stat
import struct
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, StringConstraints, TypeAdapter, ValidationError

from iceshelf_capture.errors import CaptureError
from iceshelf_capture.limits import DEFAULT_LIMITS, IsolationMode
from iceshelf_capture.models import Record

# Persisted name: kept across the rename to iceshelf-capture (ADR 0006, decision 2).
CONTROL_DIR = ".spcap"
JOURNAL_NAME = "journal.jsonl"
LOCK_NAME = "lock"
MAX_JOURNAL_BYTES = 4 * 1024 * 1024

Sha256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
# Published and staged names are plain file names inside the output directory.
FileName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")]


class Started(Record):
    schema_version: Literal["journal/1"] = "journal/1"
    event: Literal["started"] = "started"
    plan_schema: Literal[
        "plan/1",
        "plan/2",
        "plan/3",
        "plan/4",
        "plan/5",
        "plan/6",
        "textlayer-plan/1",
        "textlayer-plan/2",
        "textlayer-plan/3",
        "textlayer-plan/4",
    ]
    plan_digest: Sha256
    input_sha256: tuple[Sha256, ...] = Field(min_length=1)
    engine_versions: dict[str, str]
    isolation: IsolationMode
    limits: dict[str, float]
    # Every file name the run may publish, fixed at start, so status and resume classify
    # leftovers identically even before plan.json is published.
    artifacts: tuple[FileName, ...] = Field(min_length=1)


class Staged(Record):
    schema_version: Literal["journal/1"] = "journal/1"
    event: Literal["staged"] = "staged"
    name: FileName
    sha256: Sha256
    size_bytes: int = Field(ge=0)


class Published(Record):
    schema_version: Literal["journal/1"] = "journal/1"
    event: Literal["published"] = "published"
    name: FileName
    sha256: Sha256


class Completed(Record):
    schema_version: Literal["journal/1"] = "journal/1"
    event: Literal["complete"] = "complete"
    receipt_sha256: Sha256


JournalRecord = Started | Staged | Published | Completed
_record_adapter = TypeAdapter(Annotated[JournalRecord, Field(discriminator="event")])


@dataclass
class JournalState:
    """Derived view of a journal: the run identity and what was staged or published."""

    started: Started
    staged: dict[str, Staged] = field(default_factory=dict)
    published: dict[str, Published] = field(default_factory=dict)
    completed: Completed | None = None


def journal_path(output_dir: Path) -> Path:
    return output_dir / CONTROL_DIR / JOURNAL_NAME


def append_record(output_dir: Path, record: JournalRecord) -> None:
    """Append one record and fsync the journal and its directory before returning."""
    control = output_dir / CONTROL_DIR
    line = record.model_dump_json().encode("utf-8") + b"\n"
    descriptor = os.open(
        control / JOURNAL_NAME, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600
    )
    try:
        info = os.fstat(descriptor)
        if info.st_nlink != 1:
            raise CaptureError("Journal has multiple links.", code="RUN_BLOCKED")
        size = info.st_size
        try:
            # A short write must not be committed: roll back to the last complete record.
            if os.write(descriptor, line) != len(line):
                raise CaptureError("Journal append was incomplete.", code="RUN_BLOCKED")
            os.fsync(descriptor)
        except BaseException:
            os.ftruncate(descriptor, size)
            os.fsync(descriptor)
            raise
    finally:
        os.close(descriptor)
    directory = os.open(control, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def read_journal(output_dir: Path) -> JournalState:
    """Read and validate a journal; any malformed, reordered, or contradictory record blocks."""
    path = journal_path(output_dir)
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except PermissionError:
        raise
    except OSError:
        raise CaptureError(
            "Resume blocked: the run journal is missing.", code="RUN_BLOCKED"
        ) from None
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise CaptureError("Resume blocked: the run journal is invalid.", code="RUN_BLOCKED")
        data = stream.read(MAX_JOURNAL_BYTES + 1)
    if len(data) > MAX_JOURNAL_BYTES:
        raise CaptureError("Resume blocked: the run journal is too large.", code="RUN_BLOCKED")
    # A crash can leave a torn final line; it never carries a completed step.
    lines = data.split(b"\n")
    if lines and lines[-1] != b"":
        lines = lines[:-1]
    try:
        records = [_record_adapter.validate_json(line) for line in lines if line]
    except ValidationError:
        raise CaptureError(
            "Resume blocked: the run journal is invalid.", code="RUN_BLOCKED"
        ) from None
    if not records or not isinstance(records[0], Started):
        raise CaptureError(
            "Resume blocked: the run journal has no start record.", code="RUN_BLOCKED"
        )
    state = JournalState(started=records[0])
    artifacts = set(state.started.artifacts)
    for record in records[1:]:
        # Only names pinned at start may appear; status and resume then see the same set.
        if isinstance(record, (Staged, Published)) and record.name not in artifacts:
            raise CaptureError(
                "Resume blocked: the run journal is inconsistent.", code="RUN_BLOCKED"
            )
        if state.completed is not None or isinstance(record, Started):
            raise CaptureError(
                "Resume blocked: the run journal is inconsistent.", code="RUN_BLOCKED"
            )
        if isinstance(record, Staged):
            if record.name in state.published:
                raise CaptureError(
                    "Resume blocked: the run journal is inconsistent.", code="RUN_BLOCKED"
                )
            state.staged[record.name] = record
        elif isinstance(record, Published):
            staged = state.staged.get(record.name)
            if staged is None or staged.sha256 != record.sha256 or record.name in state.published:
                raise CaptureError(
                    "Resume blocked: the run journal is inconsistent.", code="RUN_BLOCKED"
                )
            state.published[record.name] = record
        else:
            state.completed = record
    return state


# Open file description locks of Linux. Python builds against an old C library, such as those of
# uv, have no names for them.
_F_OFD_GETLK, _F_OFD_SETLK = 36, 37
_FLOCK = "hhqqi4x"  # struct flock of 64-bit Linux: type, whence, start, length, pid


def _whole_file(kind: int) -> bytes:
    return struct.pack(_FLOCK, kind, os.SEEK_SET, 0, 0, 0)


@contextmanager
def writer_lock(output_dir: Path) -> Generator[None]:
    """Hold the exclusive single-writer lock for an output directory; fail fast if taken.

    flock is released by the kernel when the process ends, so a crash leaves no stale lock.
    """
    control = output_dir / CONTROL_DIR
    control.mkdir(mode=0o700, exist_ok=True)
    try:
        descriptor = os.open(
            control / LOCK_NAME, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600
        )
    except OSError as error:
        # A directory, a symlink, or a socket cannot be opened like this at all.
        if error.errno in (errno.EISDIR, errno.ELOOP, errno.ENXIO):
            raise CaptureError("Run lock must be a regular file.", code="RUN_BLOCKED") from None
        raise
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise CaptureError("Run lock must be a regular file.", code="RUN_BLOCKED")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise CaptureError(
                "Another process is writing to this output directory.", code="RUN_BUSY"
            ) from None
        # flock alone decides who writes. This second lock only shows the writer to
        # ``writer_active``: flock can be tried but not asked, and a reader that tries it holds it.
        try:
            fcntl.fcntl(descriptor, _F_OFD_SETLK, _whole_file(fcntl.F_WRLCK))
        except OSError as error:
            # A writer that status cannot see must not start: another program locked the file, or
            # the kernel has no lock left. Only where these locks do not exist does it go on.
            if error.errno in (errno.EAGAIN, errno.EACCES):
                raise CaptureError(
                    "Another process is writing to this output directory.", code="RUN_BUSY"
                ) from None
            if error.errno not in (errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP):
                raise
        yield
    finally:
        os.close(descriptor)


def writer_active(output_dir: Path) -> bool:
    """Whether a process holds the writer lock now.

    Creates and changes nothing and takes no lock, so it never stands in a writer's way.
    """
    control = output_dir / CONTROL_DIR
    try:
        if control.is_symlink():
            return False
        descriptor = os.open(control / LOCK_NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return False
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return False
        found = fcntl.fcntl(descriptor, _F_OFD_GETLK, _whole_file(fcntl.F_RDLCK))
        kind, *_, owner = struct.unpack(_FLOCK, found)
        # The kernel names no process for such a lock; a record lock of another program has one.
        return kind != fcntl.F_UNLCK and owner == -1
    except OSError:
        return False
    finally:
        os.close(descriptor)


@dataclass
class DirectoryReview:
    """How the entries of an output directory relate to its journal (shared by resume and status).

    leftovers: Apply's own temporary files, safe to remove before resuming.
    adoptable: final files whose hash equals their staged record; the crash happened between
        the exclusive link and the Published record, so they count as published.
    unexpected: anything else; resume and status must block.
    """

    leftovers: list[Path] = field(default_factory=list)
    adoptable: dict[str, Staged] = field(default_factory=dict)
    unexpected: list[str] = field(default_factory=list)


def file_sha256(path: Path) -> str:
    import hashlib

    digest = hashlib.sha256()
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise CaptureError("Expected a regular run file.", code="RUN_BLOCKED")
        total = 0
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            total += len(chunk)
            if total > DEFAULT_LIMITS.file_size_bytes:
                raise CaptureError("Run file exceeds its size limit.", code="RUN_BLOCKED")
            digest.update(chunk)
    return digest.hexdigest()


def review_directory(
    output_dir: Path, state: JournalState, names: set[str] | None = None
) -> DirectoryReview:
    """Classify output-directory entries against the journal without changing anything.

    ``names`` defaults to the artifact names pinned in the journal's start record.
    """
    expected = set(state.started.artifacts) if names is None else names
    review = DirectoryReview()
    for path in output_dir.iterdir():
        name = path.name
        if name == CONTROL_DIR or name in state.published:
            continue
        regular = path.is_file() and not path.is_symlink()
        staged = state.staged.get(name)
        if staged is not None and regular and file_sha256(path) == staged.sha256:
            review.adoptable[name] = staged
        elif regular and name in {n + ".tmp" for n in expected}:
            review.leftovers.append(path)
        else:
            review.unexpected.append(name)
    return review
