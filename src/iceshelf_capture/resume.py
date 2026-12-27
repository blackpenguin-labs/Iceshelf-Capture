"""Parent-only run identity, verified reuse, and journaled exclusive publication."""

import os
import signal
import stat
from contextlib import contextmanager, nullcontext
from pathlib import Path

from iceshelf_capture import __version__
from iceshelf_capture.artifact_store import ArtifactStore, unexpected_control_entry
from iceshelf_capture.errors import CaptureError, IsolationError, output_invalid
from iceshelf_capture.journal import (
    LOCK_NAME,
    MAX_JOURNAL_BYTES,
    Completed,
    JournalState,
    Published,
    Staged,
    Started,
    append_record,
    file_sha256,
    journal_path,
    read_journal,
    review_directory,
    writer_lock,
)
from iceshelf_capture.limits import DEFAULT_LIMITS
from iceshelf_capture.publication import canonical_json, sha256
from iceshelf_capture.worker_runner import inventory_snapshot_result

_ALLOW_FAULT_POINTS = False


def fault_point(name: str) -> None:
    """Only a test launcher can authorize parent SIGKILL injection."""
    if _ALLOW_FAULT_POINTS and os.environ.get("ICESHELF_CAPTURE_FAULT_POINT") == name:
        os.kill(os.getpid(), signal.SIGKILL)


def _state(directory: Path) -> str:
    from iceshelf_capture.status import run_status  # status builds on this module's peers

    return run_status(directory).state


def completed_error(directory: Path) -> CaptureError:
    """The refusal to resume a run that has a receipt or a recorded completion.

    ``RUN_COMPLETE`` tells a host to continue from the receipt, so it is given only when the
    read-only status check verifies the run. Completion evidence that is missing or
    inconsistent is ``RUN_BLOCKED``. The text is the same; resume never rewrites either.
    """
    verified = _state(directory) == "complete"
    return CaptureError(
        "Resume blocked: the run is already complete.",
        code="RUN_COMPLETE" if verified else "RUN_BLOCKED",
    )


def engine_metadata(versions, mode):
    if versions is None:
        raise IsolationError("WORKER_PROTOCOL")
    return {
        # Persisted name: kept across the rename to iceshelf-capture (ADR 0006, decision 2).
        "smartpaper_capture": __version__,
        "pikepdf": versions.pikepdf,
        "qpdf": versions.qpdf,
        "isolation": mode,
    }


class Run:
    def __init__(self, directory: Path, identity: Started, state: JournalState | None):
        self.directory = directory
        self.identity = identity
        self.state = state
        self.published = {} if state is None else dict(state.published)
        self.leftovers: list[Path] = []
        self.adopted: list[str] = []

    def check(self, names: set[str]) -> None:
        """Read-only preflight; cleanup is deferred until PDF verification succeeds."""
        state = self.state
        if state is None:
            return
        if (self.directory / "COMPLETE").exists() or state.completed is not None:
            raise completed_error(self.directory)
        if state.started != self.identity:
            raise CaptureError(
                "Resume blocked: run identity differs from started.", code="RESUME_MISMATCH"
            )
        if set(state.published) - names or set(state.staged) - names:
            raise CaptureError("Resume blocked: unexpected journal artifact.", code="RUN_BLOCKED")
        for name, record in state.published.items():
            path = self.directory / name
            try:
                # Bounded, no-follow, non-blocking streaming hash (same reader as status).
                current = file_sha256(path)
            except (OSError, CaptureError):
                current = None
            if current != record.sha256:
                raise CaptureError(
                    "Resume blocked: a published artifact is missing or changed.",
                    code="RUN_BLOCKED",
                )
        review = review_directory(self.directory, state, names)
        if review.unexpected:
            raise CaptureError(
                "Resume blocked: unexpected file in output directory.", code="RUN_BLOCKED"
            )
        self.leftovers = review.leftovers
        # Linked but not yet journaled as published (crash between link and record): the file
        # matches its staged hash, so it counts as published and is re-verified like the rest.
        self.adopted = list(review.adoptable)
        for name, staged in review.adoptable.items():
            self.published[name] = Published(name=name, sha256=staged.sha256)

    def cleanup(self) -> None:
        if self.state is not None:
            # Read-only checks and PDF verification have passed; repair only the torn tail.
            descriptor = os.open(
                journal_path(self.directory), os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
            )
            try:
                info = os.fstat(descriptor)
                if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_JOURNAL_BYTES:
                    raise CaptureError(
                        "Resume blocked: the run journal is invalid.", code="RUN_BLOCKED"
                    )
                if info.st_nlink != 1:
                    raise CaptureError(
                        "Resume blocked: the run journal has multiple links.", code="RUN_BLOCKED"
                    )
                data = os.read(descriptor, info.st_size)
                os.ftruncate(descriptor, data.rfind(b"\n") + 1)
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        for name in self.adopted:
            append_record(self.directory, self.published[name])
        for path in self.leftovers:
            path.unlink()

    def data(self, name: str) -> bytes | None:
        if name not in self.published:
            return None
        try:
            descriptor = os.open(self.directory / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(descriptor, "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise CaptureError("Expected a regular run file.", code="RUN_BLOCKED")
                chunks, total = [], 0
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    total += len(chunk)
                    if total > DEFAULT_LIMITS.file_size_bytes:
                        raise CaptureError("Run file exceeds its size limit.", code="RUN_BLOCKED")
                    chunks.append(chunk)
            data = b"".join(chunks)
            if sha256(data) == self.published[name].sha256:
                return data
        except (OSError, CaptureError):
            pass
        raise CaptureError(
            "Resume blocked: a published artifact is missing or changed.", code="RUN_BLOCKED"
        )

    def stage(self, name: str, data: bytes) -> None:
        if name in self.published:
            return
        temporary = self.directory / (name + ".tmp")
        with temporary.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        fault_point("after-temp-" + name)
        append_record(self.directory, Staged(name=name, sha256=sha256(data), size_bytes=len(data)))
        fault_point("after-staged-" + name)

    def publish(self, name: str) -> None:
        if name in self.published:
            return
        temporary = self.directory / (name + ".tmp")
        digest = sha256(temporary.read_bytes())
        os.link(temporary, self.directory / name)
        self._fsync_directory()
        fault_point("after-linked-" + name)
        record = Published(name=name, sha256=digest)
        append_record(self.directory, record)
        self.published[name] = record
        fault_point("after-published-" + name)
        temporary.unlink()
        self._fsync_directory()

    def _fsync_directory(self) -> None:
        descriptor = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def check_json(self, name: str, value: dict) -> None:
        """Read-only: published metadata must already hold exactly this value."""
        if name in self.published and self.data(name) != canonical_json(value) + b"\n":
            raise CaptureError("Resume blocked: published metadata differs.", code="RUN_BLOCKED")

    def json(self, name: str, value: dict) -> None:
        self.check_json(name, value)
        if name in self.published:
            return
        data = canonical_json(value) + b"\n"
        self.stage(name, data)
        self.publish(name)

    def complete(self, value: dict) -> None:
        fault_point("before-complete")
        self.json("COMPLETE", value)
        append_record(
            self.directory,
            Completed(receipt_sha256=sha256((self.directory / "COMPLETE").read_bytes())),
        )


@contextmanager
def _unreadable_blocks():
    """Status reports a run it may not read as blocked, so resume refuses it the same way."""
    try:
        yield
    except OSError:
        raise CaptureError(
            "Resume blocked: the run directory cannot be read.", code="RUN_BLOCKED"
        ) from None


@_unreadable_blocks()
def _refuse_blocked(output_dir: Path) -> None:
    """Read-only: refuse a finished run and the control entries that block it for status."""
    state = read_journal(output_dir)
    if (output_dir / "COMPLETE").exists() or state.completed is not None:
        raise completed_error(output_dir)
    try:
        ArtifactStore(output_dir).inspect()  # status also reads every blob; a missing one is fine
        unexpected = unexpected_control_entry(output_dir)
    except CaptureError:
        raise CaptureError(
            "Resume blocked: the artifact index is invalid.", code="RUN_BLOCKED"
        ) from None
    if unexpected:
        raise CaptureError(
            "Resume blocked: unexpected entry in the control directory.", code="RUN_BLOCKED"
        )


@contextmanager
def resume_lock(output_dir: Path, resume: bool):
    """Fail fast before inventory and hold the lock throughout resume preflight."""
    if not resume:
        yield
        return
    control = output_dir / ".spcap"
    with _unreadable_blocks():
        if output_dir.is_symlink():
            raise CaptureError(
                "Resume blocked: the run directory is a symlink.", code="RUN_BLOCKED"
            )
        # Do not create control files for a missing journal.
        if (
            not output_dir.is_dir()
            or control.is_symlink()
            or not control.is_dir()
            or not (control / "journal.jsonl").is_file()
        ):
            raise CaptureError("Resume blocked: the run journal is missing.", code="RUN_BLOCKED")
    # Taking the lock creates a missing lock file, which would already change a blocked run. No
    # crash of Apply leaves such a run, so the complete status check decides here.
    if not os.path.lexists(control / LOCK_NAME):
        _refuse_blocked(output_dir)
        if _state(output_dir) == "blocked":
            raise CaptureError("Resume blocked: status reports a blocked run.", code="RUN_BLOCKED")
    with writer_lock(output_dir):
        _refuse_blocked(output_dir)
        yield


@contextmanager
def run_context(output_dir: Path, resume: bool, identity: Started, names: set[str]):
    if not resume:
        output_dir.mkdir(parents=False, exist_ok=False)
    with nullcontext() if resume else writer_lock(output_dir):
        with _unreadable_blocks():  # a new run reads nothing here
            if resume and not (output_dir / ".spcap").is_dir():
                raise CaptureError(
                    "Resume blocked: the run journal is missing.", code="RUN_BLOCKED"
                )
            state = read_journal(output_dir) if resume else None
            run = Run(output_dir, identity, state)
            artifacts = names | {"plan.json", "manifest.json", "COMPLETE"}
            if identity.plan_schema.startswith("plan/"):
                artifacts.add("features.json")
            if set(identity.artifacts) != artifacts:
                raise CaptureError("Run artifact names are inconsistent.")
            run.check(artifacts)
        if not resume:
            append_record(output_dir, identity)
            fault_point("after-started")
        yield run


def verify_pdf(data, rotations, digests, *, mode, limits):
    """Fresh worker verification shared by all plan schemas and resumed artifacts."""
    try:
        checked = inventory_snapshot_result(data, mode=mode, limits=limits, operation="verify")
    except IsolationError as exc:
        if exc.code == "INPUT_REJECTED":
            raise output_invalid("output_unreadable") from None
        raise
    check_pdf(checked, data, rotations, digests)
    return checked


def check_pdf(checked, data, rotations, digests) -> None:
    """Compare fresh worker evidence with bytes and mapped source-page expectations."""
    inventory = checked.inventory
    if (
        inventory.source.sha256 != sha256(data)
        or inventory.source.size_bytes != len(data)
        or inventory.source.page_count != len(rotations)
        or len(inventory.pages) != len(rotations)
        or tuple(page.rotation_clockwise for page in inventory.pages) != tuple(rotations)
        or checked.page_digests != tuple(digests)
    ):
        raise output_invalid("output_pages")
