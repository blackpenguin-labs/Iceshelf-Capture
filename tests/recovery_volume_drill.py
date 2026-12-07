"""Opt-in real-volume checks for the neutral consumer, invoked by check-recovery-volumes.sh."""

import json
import os
import signal
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

from recovery_helpers import snapshot
from test_recovery_matrix import assert_published_once, launch, published

from iceshelf_capture.publication import sha256
from iceshelf_capture.status import run_status

VOLUME_BYTES = 2 * 1024 * 1024


@contextmanager
def small_volume(mountpoint):
    """Mount only inside the launcher's private mount namespace as a mapped ordinary user."""
    parent = os.environ.get("ICESHELF_CAPTURE_DRILL_PARENT_MOUNT")
    assert parent and os.readlink("/proc/self/ns/mnt") != parent
    uid_map = Path("/proc/self/uid_map").read_text().split()
    assert len(uid_map) == 3 and uid_map[0] == "0" and int(uid_map[1]) > 0 and uid_map[2] == "1"
    mountpoint.mkdir()
    subprocess.run(
        ["mount", "-t", "tmpfs", "-o", "size=2M,nr_inodes=256,mode=0700", "tmpfs", mountpoint],
        check=True,
    )
    try:
        stats = os.statvfs(mountpoint)
        assert mountpoint.is_mount() and stats.f_blocks * stats.f_frsize == VOLUME_BYTES
        yield
    finally:
        subprocess.run(["umount", mountpoint], check=True)


def assert_failure(source, workdir, original, stage, error, run_state):
    attempt = launch(source, workdir)
    assert attempt.returncode == 1, attempt.stdout + attempt.stderr
    assert json.loads(attempt.stdout) == {
        "outcome": "failed",
        "stage": stage,
        "code": "IO_ERROR",
        "action": "operator",
        "context": {"errno": error},
    }
    assert published(workdir) == ([], [])
    assert run_status(workdir / "job" / "run").state == run_state
    assert sha256(source.read_bytes()) == original


def two_restarts(source, workdir, original, processing):
    def restart(expected_processing, expected_acknowledgement):
        attempt = launch(source, workdir)
        assert attempt.returncode == 0, attempt.stdout + attempt.stderr
        report = json.loads(attempt.stdout)
        assert report["outcome"] == "published"
        assert (report["processing"], report["acknowledgement"]) == (
            expected_processing,
            expected_acknowledgement,
        )
        assert_published_once(source, workdir, original, report)

    start = time.monotonic()
    restart(processing, "recorded")
    elapsed = time.monotonic() - start
    completed = snapshot(workdir)
    restart("kept", "kept")
    assert snapshot(workdir) == completed
    print(f"First restart verified the receipt and acknowledgement in {elapsed:.2f} s.")


def test_full_staging_volume(source, tmp_path):
    original = sha256(source.read_bytes())
    volume = tmp_path / "tiny-volume"
    with small_volume(volume):
        workdir = volume / "host"
        workdir.mkdir()
        stopped = launch(source, workdir, owner="capture", boundary="after-started")
        assert stopped.returncode == -signal.SIGKILL, stopped.stdout + stopped.stderr
        filler = volume / "drill-filler"
        with filler.open("xb") as stream:
            stats = os.statvfs(volume)
            available = stats.f_bavail * stats.f_frsize
            assert 0 < available <= VOLUME_BYTES
            os.posix_fallocate(stream.fileno(), 0, available)
        assert os.statvfs(volume).f_bavail == 0
        assert_failure(source, workdir, original, "process", "ENOSPC", "resumable")
        run = workdir / "job" / "run"
        assert (run / "result-1.pdf.tmp").is_file() and not (run / "result-1.pdf").exists()
        filler.unlink()
        two_restarts(source, workdir, original, "resumed")


def test_read_only_store_volume(source, tmp_path):
    original = sha256(source.read_bytes())
    workdir = tmp_path / "host"
    workdir.mkdir()
    store = workdir / "store"
    with small_volume(store):
        # Supplying source and target avoids replaying host UID/GID mount options
        # inside a namespace that maps the ordinary user to UID 0.
        subprocess.run(["mount", "-t", "tmpfs", "-o", "remount,ro", "tmpfs", store], check=True)
        assert os.statvfs(store).f_flag & os.ST_RDONLY
        assert_failure(source, workdir, original, "publish", "EROFS", "complete")
        subprocess.run(["mount", "-t", "tmpfs", "-o", "remount,rw", "tmpfs", store], check=True)
        two_restarts(source, workdir, original, "kept")


def test_store_permission_denied(source, tmp_path):
    assert os.geteuid() != 0
    status = Path("/proc/self/status").read_text()
    assert int(status.split("CapEff:")[1].split()[0], 16) == 0
    original = sha256(source.read_bytes())
    workdir = tmp_path / "host"
    workdir.mkdir()
    store = workdir / "store"
    store.mkdir(mode=0o500)
    try:
        assert_failure(source, workdir, original, "publish", "EACCES", "complete")
    finally:
        store.chmod(0o700)
    two_restarts(source, workdir, original, "kept")
