"""Bounded supervision of readiness probes (#25, review of PR #222).

A write test blocked in a system call cannot be interrupted, and a host calls readiness again
and again. A probe that misses its caller's deadline therefore keeps its place: a later call
for the same directory waits for it instead of starting another, the number of outstanding
probes is capped, and a probe that cannot start is a reason, never an exception.
"""

import errno
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from iceshelf_capture import readiness, worker_runner
from iceshelf_capture.errors import IsolationError
from tests.readiness_helpers import inject_fault, summary

PREFIX = readiness.TEMPORARY_PREFIX


def temporaries(directory: Path) -> list[str]:
    return [path.name for path in directory.iterdir() if path.name.startswith(PREFIX)]


def drained(probes) -> None:
    """Wait until every released probe has finished, so no test leaves one behind."""
    deadline = time.monotonic() + 60
    while probes.outstanding() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert probes.outstanding() == 0


@pytest.fixture
def blocked_fsync(monkeypatch):
    """``os.fsync`` blocks until released; each blocked call is recorded."""
    drained(readiness._storage_probes)  # Probes released by earlier tests may still finish.
    release, calls, real = threading.Event(), [], os.fsync

    def hanging(descriptor):
        if not release.is_set():
            calls.append(descriptor)
            release.wait(60)
        return real(descriptor)

    monkeypatch.setattr(readiness.os, "fsync", hanging)
    yield release, calls
    release.set()
    drained(readiness._storage_probes)


def unavailable(languages, deadline):
    """Isolation is not under test: the readiness job fails at once."""
    raise IsolationError("ISOLATION_UNAVAILABLE")


def test_repeated_timeouts_reuse_the_blocked_write_test(tmp_path, blocked_fsync, monkeypatch):
    release, calls = blocked_fsync
    monkeypatch.setattr(readiness, "_probe", unavailable)
    for _ in range(5):
        started = time.monotonic()
        result = readiness.check_readiness([tmp_path], min_free_bytes=0, timeout=0.2)
        # Each call returns at its deadline, not when the blocked sync returns.
        assert time.monotonic() - started < 2
        assert summary(result)[-1] == ("storage", 1, "failed", "storage_timeout")
    # One thread, one descriptor pair, and one temporary file, however often it is called.
    assert len(calls) == 1
    assert readiness._storage_probes.outstanding() == 1
    assert len(temporaries(tmp_path)) == 1
    release.set()
    drained(readiness._storage_probes)
    assert readiness._storage_reasons((tmp_path,), 0, time.monotonic() + 30) == [None]
    assert temporaries(tmp_path) == []


def read_only(path: Path) -> None:
    path.mkdir()
    path.chmod(0o555)


@pytest.mark.parametrize(
    ("replace", "reason"),
    [
        pytest.param(lambda path: None, "directory_missing", id="missing"),
        pytest.param(Path.touch, "not_a_directory", id="file"),
        pytest.param(
            read_only,
            "not_writable",
            id="read-only",
            marks=pytest.mark.skipif(
                os.geteuid() == 0, reason="A privileged process may write into mode 0555."
            ),
        ),
    ],
)
def test_an_earlier_calls_probe_does_not_answer_for_a_replaced_path(
    tmp_path, blocked_fsync, monkeypatch, replace, reason
):
    release, calls = blocked_fsync
    monkeypatch.setattr(readiness, "_probe", unavailable)
    store = tmp_path / "store"
    store.mkdir()
    first = readiness.check_readiness([store], min_free_bytes=0, timeout=0.2)
    assert summary(first)[-1] == ("storage", 1, "failed", "storage_timeout")
    blocked = readiness._storage_probes._running[str(store)]
    # Recovery moves the directory away while the probe is blocked on its descriptor.
    store.rename(tmp_path / "moved")
    replace(store)
    threading.Timer(0.3, release.set).start()
    later = readiness.check_readiness([store], min_free_bytes=0, timeout=30)
    # The blocked probe succeeded, but for the directory it had opened, not the one now there.
    assert blocked.done and blocked.error is None and isinstance(blocked.value, int)
    assert summary(later)[-1] == ("storage", 1, "failed", reason)
    assert len(calls) == 1


def test_one_absolute_path_is_one_probe_under_any_spelling(tmp_path, blocked_fsync, monkeypatch):
    _, calls = blocked_fsync
    monkeypatch.chdir(tmp_path.parent)
    # ``..`` is not collapsed: through a symlink it can name another directory.
    spellings = (tmp_path, Path(tmp_path.name), Path(f"./{tmp_path.name}/"))
    reasons = readiness._storage_reasons(spellings, 0, time.monotonic() + 0.2)
    assert reasons == ["storage_timeout"] * 3
    assert len(calls) == 1


def test_outstanding_write_tests_are_capped(tmp_path, blocked_fsync, monkeypatch):
    release, calls = blocked_fsync
    monkeypatch.setattr(readiness, "STORAGE_PROBES", 2)
    directories = [tmp_path / name for name in ("a", "b", "c")]
    for directory in directories:
        directory.mkdir()
    reasons = readiness._storage_reasons(directories, 0, time.monotonic() + 0.2)
    assert reasons == ["storage_timeout", "storage_timeout", "probe_limit"]
    assert len(calls) == 2
    assert temporaries(directories[2]) == []
    release.set()
    drained(readiness._storage_probes)
    assert readiness._storage_reasons(directories[2:], 0, time.monotonic() + 30) == [None]


def test_each_caller_applies_its_own_threshold_to_a_shared_probe(tmp_path):
    free = os.statvfs(tmp_path)
    available = free.f_bavail * free.f_frsize
    low, high = readiness._storage_reasons((tmp_path, tmp_path), 0, time.monotonic() + 30)
    assert (low, high) == (None, None)
    above = readiness._storage_reasons((tmp_path,), available * 2, time.monotonic() + 30)
    assert above == ["below_threshold"]


NOT_RUN = [
    ("pdfium", None, "skipped", "no_worker_result"),
    ("qpdf", None, "skipped", "no_worker_result"),
    ("zxing", None, "skipped", "no_worker_result"),
    ("tesseract", None, "skipped", "not_requested"),
]


def test_outstanding_readiness_jobs_are_capped(monkeypatch):
    release, calls = threading.Event(), []

    def blocked(languages, deadline):
        calls.append(languages)
        release.wait(60)
        raise IsolationError("WORKER_CRASH")

    drained(readiness._worker_probes)
    monkeypatch.setattr(readiness, "WORKER_PROBES", 1)
    monkeypatch.setattr(readiness, "_probe", blocked)
    try:
        first = readiness.check_readiness(timeout=0.2)
        second = readiness.check_readiness(timeout=0.2)
        assert summary(first) == [("isolation", None, "failed", "worker_timeout"), *NOT_RUN]
        assert summary(second) == [("isolation", None, "failed", "probe_limit"), *NOT_RUN]
        assert len(calls) == 1
    finally:
        release.set()
        drained(readiness._worker_probes)
    third = readiness.check_readiness(timeout=5)
    assert summary(third) == [("isolation", None, "failed", "worker_crash"), *NOT_RUN]
    assert len(calls) == 2


def slow_stage(monkeypatch, seconds: float) -> None:
    """Staging the readiness job takes ``seconds`` longer, as on a slow temporary directory."""
    real = readiness.staged_job

    @contextmanager
    def slow(data):
        with real(data) as staged:
            time.sleep(seconds)
            yield staged

    monkeypatch.setattr(readiness, "staged_job", slow)


def test_a_stage_that_outlasts_the_deadline_starts_no_worker(monkeypatch):
    launched, real_popen = [], worker_runner.subprocess.Popen

    def record(*args, **kwargs):
        launched.append(args)
        return real_popen(*args, **kwargs)

    drained(readiness._worker_probes)
    monkeypatch.setattr(worker_runner.subprocess, "Popen", record)
    slow_stage(monkeypatch, 0.5)
    started = time.monotonic()
    result = readiness.check_readiness(timeout=0.2)
    assert time.monotonic() - started < 2
    assert summary(result) == [("isolation", None, "failed", "worker_timeout"), *NOT_RUN]
    drained(readiness._worker_probes)  # The abandoned job finishes staging and gives up.
    assert launched == []


def test_a_slow_stage_leaves_the_worker_only_the_rest_of_the_deadline(monkeypatch):
    inject_fault(monkeypatch, "sleep")
    slow_stage(monkeypatch, 1.5)
    deadline = time.monotonic() + 2.0
    with pytest.raises(IsolationError, match="WORKER_TIMEOUT"):
        readiness._probe((), deadline)
    # Stopped at the caller's deadline, not a full budget after staging (3.5 s).
    assert time.monotonic() < deadline + 1.0


def test_a_thread_that_cannot_start_is_a_reason_not_an_exception(tmp_path, monkeypatch):
    def refused(self):
        raise RuntimeError("can't start new thread")

    before = readiness._worker_probes.outstanding(), readiness._storage_probes.outstanding()
    monkeypatch.setattr(readiness._Task, "start", refused)
    result = readiness.check_readiness([tmp_path], min_free_bytes=0)
    assert summary(result) == [
        ("isolation", None, "failed", "worker_failed"),
        *NOT_RUN,
        ("storage", 1, "failed", "io_error"),
    ]
    # A thread that never started holds no place.
    assert readiness._worker_probes.outstanding() <= before[0]
    assert readiness._storage_probes.outstanding() <= before[1]


def test_a_blocked_open_keeps_its_place_too(tmp_path, monkeypatch):
    release, calls, real = threading.Event(), [], os.open

    def hanging(path, flags, *args, **kwargs):
        if flags & os.O_DIRECTORY and not release.is_set():
            calls.append(path)
            release.wait(60)
            raise OSError(errno.EIO, "synthetic failure")
        return real(path, flags, *args, **kwargs)

    monkeypatch.setattr(readiness.os, "open", hanging)
    try:
        for _ in range(3):
            reasons = readiness._storage_reasons((tmp_path,), 0, time.monotonic() + 0.2)
            assert reasons == ["storage_timeout"]
        assert len(calls) == 1
    finally:
        release.set()
        drained(readiness._storage_probes)


def test_a_relative_directory_without_a_working_directory_is_missing(tmp_path, monkeypatch):
    gone = tmp_path / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()
    reasons = readiness._storage_reasons((Path("store"),), 0, time.monotonic() + 30)
    assert reasons == ["directory_missing"]
