"""Readiness of the conditions Capture owns (``readiness/1``, #25).

``check_readiness`` proves strict isolation by running one synthetic job through the worker
launcher that document jobs use, reads inside that worker the engines the job used, and tests
each directory a caller names with one temporary file that is created, synced, and removed.
A host condition never raises: a missing prerequisite, a hanging or crashing worker, or an
unwritable directory becomes a check with a reason, and ``timeout`` bounds the whole call.
Malformed arguments raise ``CaptureError`` (``REJECTED``) before any check runs.

The parent imports no PDF or imaging library (ADR 0002): the job's input is the fixed bytes of
``PROBE_PDF`` and only the worker opens them. Queue and lease health, policy availability, and
publication health are host checks (ADR 0003); the host combines them with this report.
"""

import errno
import math
import os
import secrets
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from functools import partial
from os import PathLike
from pathlib import Path

from pydantic import TypeAdapter, ValidationError

from iceshelf_capture import __version__
from iceshelf_capture.errors import CaptureError, IsolationError
from iceshelf_capture.limits import DEFAULT_LIMITS
from iceshelf_capture.models_readiness import (
    MAX_DIRECTORIES,
    MAX_OCR_LANGUAGES,
    Readiness,
    ReadinessCheck,
    ReadinessProbe,
    ReadinessReason,
    reason_status,
)
from iceshelf_capture.models_recognition import Language
from iceshelf_capture.worker_protocol import WorkerRequest
from iceshelf_capture.worker_runner import run_worker, staged_job

DEFAULT_TIMEOUT = 60.0
MAX_TIMEOUT = 600.0
# Outstanding probes across all calls of this process: write tests and readiness jobs.
STORAGE_PROBES = MAX_DIRECTORIES
WORKER_PROBES = 8
TEST_BYTES = bytes(4096)
TEMPORARY_PREFIX = ".iceshelf-capture-readiness-"
_LANGUAGES = TypeAdapter(tuple[Language, ...])


def _probe_pdf() -> bytes:
    """One 72 x 72 pt page with a dark square: fixed text with exact cross-reference offsets."""
    content = b"0 g 18 18 36 36 re f"
    bodies = (
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 72 72] /Resources << >> /Contents 4 0 R >>",
        b"<< /Length %d >>\nstream\n%s\nendstream" % (len(content), content),
    )
    pdf = bytearray(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for number, body in enumerate(bodies, start=1):
        offsets.append(len(pdf))
        pdf += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    xref = len(pdf)
    pdf += b"xref\n0 %d\n0000000000 65535 f \n" % (len(bodies) + 1)
    pdf += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    pdf += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(bodies) + 1,
        xref,
    )
    return bytes(pdf)


PROBE_PDF = _probe_pdf()


def _arguments(
    directories: Sequence[str | PathLike[str]],
    min_free_bytes: int | None,
    ocr_languages: Sequence[str],
    timeout: float,
) -> tuple[tuple[Path, ...], int, tuple[str, ...], float]:
    """Validated arguments of ``check_readiness``. Messages never repeat a caller's value."""
    if isinstance(directories, str | bytes) or isinstance(ocr_languages, str | bytes):
        raise CaptureError("Pass directories and OCR languages as sequences, not one string.")
    try:
        paths = tuple(Path(directory) for directory in directories)
    except TypeError:
        raise CaptureError("Directories must be paths.") from None
    if len(paths) > MAX_DIRECTORIES:
        raise CaptureError(f"At most {MAX_DIRECTORIES} directories can be checked.")
    if paths and min_free_bytes is None:
        raise CaptureError("Name a free-space threshold for the directories; Capture sets none.")
    if not paths and min_free_bytes is not None:
        raise CaptureError("A free-space threshold needs at least one directory.")
    if min_free_bytes is not None and (type(min_free_bytes) is not int or min_free_bytes < 0):
        raise CaptureError("The free-space threshold is a whole number of bytes, at least 0.")
    languages: tuple[str, ...] = ()
    try:
        languages = _LANGUAGES.validate_python(tuple(ocr_languages))
        valid = len(set(languages)) == len(languages) <= MAX_OCR_LANGUAGES
    except (TypeError, ValidationError):
        valid = False
    if not valid:
        raise CaptureError(
            f"OCR languages are unique Tesseract codes such as deu, at most {MAX_OCR_LANGUAGES}."
        )
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, int | float)
        or not (math.isfinite(timeout) and 0 < timeout <= MAX_TIMEOUT)
    ):
        raise CaptureError(f"The timeout is a number of seconds above 0, at most {MAX_TIMEOUT:g}.")
    return paths, min_free_bytes or 0, languages, float(timeout)


class _Task(threading.Thread):
    """A daemon thread read by a deadline; a caller that misses it stops waiting."""

    def __init__(self, function: Callable[[], object]):
        super().__init__(daemon=True)
        self._function = function
        self.started = time.monotonic()
        self.done = False
        self.value: object = None
        self.error: BaseException | None = None

    def run(self) -> None:
        try:
            self.value = self._function()
        except BaseException as error:  # Reported as a reason, never re-raised.
            self.error = error
        finally:
            self.done = True

    def refuse(self, error: BaseException) -> None:
        """The host could not start the thread: a finished task with that error."""
        self.error, self.done = error, True

    def finish(self, deadline: float) -> bool:
        if not self.done:
            self.join(max(0.0, deadline - time.monotonic()))
        return self.done


class _Probes:
    """The outstanding probes of one kind across all calls of this process.

    A blocked system call cannot be interrupted, so a probe that misses its caller's deadline
    keeps running and keeps its place until it returns. A later call with the same key waits
    for it instead of starting another, and no probe starts while ``limit`` are outstanding,
    so repeated timeouts cannot pile up threads, descriptors, or temporary files. A caller
    accepts only a probe that started during its call: see ``_storage_reasons``.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._running: dict[object, _Task] = {}

    def _prune(self) -> None:
        self._running = {key: task for key, task in self._running.items() if not task.done}

    def outstanding(self) -> int:
        with self._lock:
            self._prune()
            return len(self._running)

    def join(self, key: object, function: Callable[[], object], limit: int) -> _Task | None:
        """The running probe of ``key``, a new one, or None when ``limit`` are outstanding."""
        with self._lock:
            self._prune()
            task = self._running.get(key)
            if task is None and len(self._running) < limit:
                task = _Task(function)
                try:
                    task.start()
                except RuntimeError as error:  # The host cannot start another thread.
                    task.refuse(error)
                else:
                    self._running[key] = task
            return task


_storage_probes = _Probes()
_worker_probes = _Probes()


_NOT_WRITABLE = {errno.EACCES, errno.EPERM, errno.EROFS}
_NO_SPACE = {errno.ENOSPC, errno.EDQUOT}


def _write_reason(error: OSError) -> ReadinessReason:
    if error.errno in _NOT_WRITABLE:
        return "not_writable"
    return "no_space" if error.errno in _NO_SPACE else "io_error"


def _write_test(directory: int) -> ReadinessReason | None:
    """Create, sync, and remove one new file, then sync the directory. Nothing else is opened."""
    name = TEMPORARY_PREFIX + secrets.token_hex(8)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        descriptor = os.open(name, flags, 0o600, dir_fd=directory)
    except OSError as error:
        return _write_reason(error)
    reason = None
    try:
        try:
            if os.write(descriptor, TEST_BYTES) != len(TEST_BYTES):
                reason = "no_space"
            else:
                os.fsync(descriptor)
        finally:
            os.close(descriptor)
    except OSError as error:
        reason = _write_reason(error)
    try:
        os.unlink(name, dir_fd=directory)
    except OSError:
        return "io_error"  # A file left behind is never a pass.
    try:
        os.fsync(directory)
    except OSError as error:
        reason = reason or _write_reason(error)
    return reason


def _measure(directory: Path) -> ReadinessReason | int:
    """The reason a write test failed, or the bytes available to unprivileged users."""
    try:
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError as error:
        missing = {errno.ENOENT: "directory_missing", errno.ENOTDIR: "not_a_directory"}
        return missing.get(error.errno) or _write_reason(error)
    try:
        reason = _write_test(descriptor)
        if reason is not None:
            return reason
        stats = os.fstatvfs(descriptor)
        return stats.f_bavail * stats.f_frsize
    except OSError as error:
        return _write_reason(error)
    finally:
        os.close(descriptor)


def _against(measured: ReadinessReason | int, min_free_bytes: int) -> ReadinessReason | None:
    if isinstance(measured, int):
        return "below_threshold" if measured < min_free_bytes else None
    return measured


def _storage(directory: Path, min_free_bytes: int) -> ReadinessReason | None:
    return _against(_measure(directory), min_free_bytes)


def _absolute(directory: Path) -> Path:
    """The probe's key and target. ``..`` stays uncollapsed: it may follow a symlink."""
    try:
        return Path(directory).absolute()
    except OSError:  # The working directory is gone; the relative path then names nothing.
        return Path(directory)


def _storage_reasons(
    directories: Sequence[Path], min_free_bytes: int, deadline: float
) -> list[ReadinessReason | None]:
    """Concurrent write tests; each caller applies its own threshold to a shared probe.

    Only a probe started during this call answers for it. One that an earlier call started
    holds a descriptor of whatever directory was at the path then, which a rename or a new
    mount may since have replaced, so the call waits for it and then probes the path afresh.
    The second round cannot meet an earlier probe again: the key's old probe has finished.
    """
    since = time.monotonic()
    paths = [_absolute(directory) for directory in directories]
    reasons: dict[int, ReadinessReason | None] = {}
    pending = dict(enumerate(paths))
    while pending:
        tasks = {
            index: _storage_probes.join(str(path), partial(_measure, path), STORAGE_PROBES)
            for index, path in pending.items()
        }
        earlier = {}
        for index, task in tasks.items():
            if task is None:
                reasons[index] = "probe_limit"
            elif not task.finish(deadline):
                reasons[index] = "storage_timeout"
            elif task.started < since:
                earlier[index] = pending[index]
            elif task.error is not None:
                reasons[index] = "io_error"
            else:
                reasons[index] = _against(task.value, min_free_bytes)
        pending = earlier
    return [reasons[index] for index in range(len(paths))]


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise IsolationError("WORKER_TIMEOUT")
    return remaining


def _probe(languages: tuple[str, ...], deadline: float) -> ReadinessProbe:
    """One synthetic job through the normal launcher, always strict, within the deadline.

    Staging can block, so the budget is measured after it, and the launcher gets the absolute
    deadline: it starts no worker after the deadline and stops the worker's process group at it.
    """
    _remaining(deadline)
    with staged_job(PROBE_PDF) as (source, _):
        request = WorkerRequest(
            operation="readiness", input_path=str(source), ocr_languages=languages
        )
        limits = replace(DEFAULT_LIMITS, wall_seconds_per_child=_remaining(deadline))
        response = run_worker(request, mode="strict", limits=limits, deadline=deadline)
    probe = response.result
    if not isinstance(probe, ReadinessProbe) or len(probe.tessdata) != len(languages):
        raise IsolationError("WORKER_PROTOCOL")
    return probe


_WORKER_REASONS: dict[str, ReadinessReason] = {
    "WORKER_TIMEOUT": "worker_timeout",
    "WORKER_CRASH": "worker_crash",
    "RESOURCE_LIMIT": "worker_resource_limit",
    "WORKER_PROTOCOL": "worker_protocol",
}


def _worker_reason(error: BaseException) -> ReadinessReason:
    if not isinstance(error, IsolationError):
        return "worker_failed"
    if error.code == "ISOLATION_UNAVAILABLE":
        mismatch = error.context.get("worker") == "unsupported_installation"
        return "installation_mismatch" if mismatch else "isolation_unavailable"
    return _WORKER_REASONS.get(error.code, "worker_failed")


def _check(name, reason: ReadinessReason | None, target: int | None = None) -> ReadinessCheck:
    return ReadinessCheck(check=name, target=target, status=reason_status(reason), reason=reason)


def _report(
    languages: tuple[str, ...],
    worker: _Task | None,
    deadline: float,
    storage: list[ReadinessReason | None],
) -> Readiness:
    probe = None
    if worker is None:
        isolation = "probe_limit"
    elif not worker.finish(deadline):
        isolation = "worker_timeout"
    elif worker.error is not None:
        isolation = _worker_reason(worker.error)
    else:
        probe = worker.value
        isolation = None if probe.isolation.enforced else "isolation_not_enforced"
    checks = [_check("isolation", isolation)]
    if probe is None:
        checks += [_check(name, "no_worker_result") for name in ("pdfium", "qpdf", "zxing")]
        checks.append(_check("tesseract", "no_worker_result" if languages else "not_requested"))
        checks += [_check("tessdata", "no_worker_result", n) for n in range(1, len(languages) + 1)]
    else:
        checks += [_check(engine.check, engine.reason) for engine in probe.engines]
        checks += [
            _check("tessdata", None if present else "tessdata_missing", number)
            for number, present in enumerate(probe.tessdata, start=1)
        ]
    checks += [_check("storage", reason, number) for number, reason in enumerate(storage, 1)]
    return Readiness(
        status="not_ready" if any(check.status == "failed" for check in checks) else "ready",
        package_version=__version__,
        checks=tuple(checks),
        engines=probe.identities if probe is not None else (),
    )


def check_readiness(
    directories: Sequence[str | PathLike[str]] = (),
    *,
    min_free_bytes: int | None = None,
    ocr_languages: Sequence[str] = (),
    timeout: float = DEFAULT_TIMEOUT,
) -> Readiness:
    """Report whether this installation can run Capture's isolated work now.

    ``directories`` are the host's storage paths that Capture writes to; each needs
    ``min_free_bytes`` (bytes available to unprivileged users), which the caller chooses.
    ``ocr_languages`` are Tesseract codes whose data must be present; request ``osd`` too when
    a profile detects orientation. The worker and the directories are checked concurrently,
    and the call returns within about ``timeout`` seconds. A probe that misses the deadline
    keeps running until its system call returns; later calls wait for it instead of starting
    another, and at most ``STORAGE_PROBES`` write tests and ``WORKER_PROBES`` jobs are
    outstanding at a time.
    """
    paths, threshold, languages, seconds = _arguments(
        directories, min_free_bytes, ocr_languages, timeout
    )
    deadline = time.monotonic() + seconds
    # Jobs are never shared: each call proves isolation with its own job.
    worker = _worker_probes.join(object(), partial(_probe, languages, deadline), WORKER_PROBES)
    storage = _storage_reasons(paths, threshold, deadline)
    return _report(languages, worker, deadline, storage)
