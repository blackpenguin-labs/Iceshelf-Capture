"""The storage part of readiness/1: writable directories and free space (#25).

Each named directory gets one temporary file that is created, synced, and removed. No other
file in it is opened, and the directory is unchanged afterwards. Capture sets no threshold.
"""

import errno
import math
import os
import threading
import time
from pathlib import Path

import pytest

from iceshelf_capture import readiness
from iceshelf_capture.diagnostics import error_report
from iceshelf_capture.errors import CaptureError


def snapshot(directory: Path) -> dict[str, tuple[bytes, int]]:
    """Every entry with its bytes and modification time: proof that nothing was touched."""
    return {
        path.name: (path.read_bytes(), path.stat().st_mtime_ns)
        for path in sorted(directory.iterdir())
    }


def occupied(tmp_path: Path) -> Path:
    directory = tmp_path / "store"
    directory.mkdir()
    (directory / "kept.bin").write_bytes(b"existing host data")
    return directory


def test_a_writable_directory_passes_and_stays_unchanged(tmp_path):
    directory = occupied(tmp_path)
    before = snapshot(directory)
    assert readiness._storage(directory, 0) is None
    assert snapshot(directory) == before


def test_a_threshold_above_the_available_space_fails(tmp_path):
    directory = occupied(tmp_path)
    available = os.statvfs(directory).f_bavail * os.statvfs(directory).f_frsize
    before = snapshot(directory)
    assert readiness._storage(directory, available + 2**40) == "below_threshold"
    assert readiness._storage(directory, 1) is None
    assert snapshot(directory) == before


def test_a_missing_path_or_a_file_is_not_a_storage_directory(tmp_path):
    file = tmp_path / "file"
    file.write_bytes(b"x")
    assert readiness._storage(tmp_path / "missing", 0) == "directory_missing"
    assert readiness._storage(file, 0) == "not_a_directory"
    assert readiness._storage(file / "below", 0) == "not_a_directory"
    assert file.read_bytes() == b"x"


def test_a_directory_without_write_permission_is_not_writable(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("A privileged process may write into a mode-0555 directory.")
    directory = occupied(tmp_path)
    before = snapshot(directory)
    directory.chmod(0o555)
    try:
        assert readiness._storage(directory, 0) == "not_writable"
    finally:
        directory.chmod(0o755)
    assert snapshot(directory) == before


@pytest.mark.parametrize(
    ("call", "code", "reason"),
    [
        ("open", errno.EACCES, "not_writable"),
        ("open", errno.EROFS, "not_writable"),
        ("open", errno.ENOSPC, "no_space"),
        ("write", errno.ENOSPC, "no_space"),
        ("fsync", errno.EDQUOT, "no_space"),
        ("fsync", errno.EROFS, "not_writable"),
        ("fsync", errno.EIO, "io_error"),
        ("fstatvfs", errno.EIO, "io_error"),
    ],
)
def test_operating_system_failures_map_to_a_reason_and_leave_no_file(
    tmp_path, monkeypatch, call, code, reason
):
    """Faults are injected at the call; only the temporary file may be affected."""
    directory = occupied(tmp_path)
    before = snapshot(directory)
    real = getattr(os, call)

    def failing(*args, **kwargs):
        # The directory itself is opened with O_DIRECTORY; fail only the file operations.
        if call == "open" and kwargs.get("dir_fd") is None:
            return real(*args, **kwargs)
        raise OSError(code, "synthetic failure")

    monkeypatch.setattr(readiness.os, call, failing)
    assert readiness._storage(directory, 0) == reason
    monkeypatch.undo()
    assert snapshot(directory) == before


def test_a_failed_removal_is_reported_and_never_a_pass(tmp_path, monkeypatch):
    directory = occupied(tmp_path)

    def failing(*args, **kwargs):
        raise OSError(errno.EIO, "synthetic failure")

    monkeypatch.setattr(readiness.os, "unlink", failing)
    assert readiness._storage(directory, 0) == "io_error"
    monkeypatch.undo()
    leftovers = [path for path in directory.iterdir() if path.name != "kept.bin"]
    assert [path.name.startswith(".iceshelf-capture-readiness-") for path in leftovers] == [True]


def test_a_hanging_directory_is_bounded_by_the_deadline(tmp_path, monkeypatch):
    first, second = occupied(tmp_path), tmp_path / "second"
    second.mkdir()
    release = threading.Event()
    real = os.fsync

    def hanging(descriptor):
        release.wait(60)
        return real(descriptor)

    monkeypatch.setattr(readiness.os, "fsync", hanging)
    reasons = readiness._storage_reasons((first, second), 0, time.monotonic() + 0.5)
    assert reasons == ["storage_timeout", "storage_timeout"]
    release.set()
    # The abandoned checks finish once released and remove their own temporary files.
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline and (
        sorted(path.name for path in first.iterdir()) != ["kept.bin"] or any(second.iterdir())
    ):
        time.sleep(0.05)
    assert sorted(path.name for path in first.iterdir()) == ["kept.bin"]
    assert not any(second.iterdir())


@pytest.mark.parametrize(
    "arguments",
    [
        dict(directories=["/srv"]),
        dict(min_free_bytes=0),
        dict(directories=["/srv"], min_free_bytes=-1),
        dict(directories=["/srv"], min_free_bytes=True),
        dict(directories=["/srv"], min_free_bytes=1.5),
        dict(directories=["/srv"] * 33, min_free_bytes=0),
        dict(ocr_languages=["eng", "eng"]),
        dict(ocr_languages=["../eng"]),
        dict(ocr_languages=["eng"] * 17),
        dict(ocr_languages="eng"),
        dict(timeout=0),
        dict(timeout=-1),
        dict(timeout=math.nan),
        dict(timeout=601),
        dict(timeout=True),
    ],
)
def test_invalid_arguments_are_rejected_before_any_check_runs(arguments, monkeypatch):
    monkeypatch.setattr(readiness, "run_worker", lambda *a, **k: pytest.fail("worker started"))
    with pytest.raises(CaptureError) as caught:
        readiness.check_readiness(**arguments)
    report = error_report(caught.value)
    assert (report.code, report.action) == ("REJECTED", "correct")
    assert "/srv" not in report.model_dump_json()
