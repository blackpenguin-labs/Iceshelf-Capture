"""Non-regular PDF inputs fail promptly instead of blocking outside the worker (#165).

The CLI runs as a subprocess with a timeout, so a regression reports a timeout error instead of
hanging the suite. No process ever opens a FIFO for writing.
"""

import hashlib
import json
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest
from resume_helpers import cli as apply_cli
from resume_helpers import setup_run

from examples.make_sample import make_sample
from iceshelf_capture import pdf_io
from iceshelf_capture.core import source_sha256
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.journal import writer_lock

CLI = "from iceshelf_capture.cli import app; app()"

# Generous for a rejected run; a blocked FIFO open would exceed it by far.
TIMEOUT_SECONDS = 60


def _cli(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", CLI, *arguments, "--isolation", "limits-only"],
        capture_output=True,
        text=True,
        timeout=TIMEOUT_SECONDS,
    )


@pytest.fixture(params=("fifo", "symlink"))
def install_special_input(request):
    """Put a FIFO, or a symlink to a FIFO, at the given path and return that path."""

    def install(target: Path) -> Path:
        target.unlink(missing_ok=True)
        fifo = target.with_name(f"{target.name}-target.fifo")
        os.mkfifo(fifo, mode=0o600)
        if request.param == "fifo":
            fifo.rename(target)
            return target
        target.symlink_to(fifo)
        return target

    return install


def test_fifo_inspect_rejected_promptly(install_special_input, tmp_path):
    source = install_special_input(tmp_path / "input.pdf")
    result = _cli("inspect", str(source))
    assert result.returncode == 1, (result.stdout, result.stderr)
    assert "Error:" in result.stderr
    assert "regular file" in result.stderr


def test_reference_consumer_rejects_a_fifo_without_writing(install_special_input, tmp_path):
    source = install_special_input(tmp_path / "input.pdf")
    workdir = tmp_path / "host"
    workdir.mkdir()
    example = Path(__file__).resolve().parents[1] / "examples" / "neutral_consumer.py"
    result = subprocess.run(
        [sys.executable, "-I", str(example), str(source), str(workdir)],
        capture_output=True,
        text=True,
        timeout=TIMEOUT_SECONDS,
    )
    assert result.returncode == 1, result.stderr
    assert json.loads(result.stdout) == {
        "outcome": "rejected",
        "stage": "accept",
        "code": "INPUT_REJECTED",
        "action": "correct",
        "context": {},
    }
    assert list(workdir.iterdir()) == []


def test_fifo_resume_rejected_and_lock_released(install_special_input, tmp_path):
    paths, plan, out, _ = setup_run(tmp_path, 1)
    crashed = apply_cli(paths, plan, out, fault="after-published-result.pdf")
    assert crashed.returncode == -signal.SIGKILL, crashed.stderr
    source = install_special_input(paths[0])
    result = _cli("apply", str(plan), "--input", str(source), "--output-dir", str(out), "--resume")
    assert result.returncode == 1, (result.stdout, result.stderr)
    assert "Error:" in result.stderr
    assert "regular file" in result.stderr
    # Reacquiring the lock after the rejected subprocess has exited shows only that no lock
    # outlives the process; the subprocess never held the lock to begin with.
    with writer_lock(out):
        pass


def test_regular_and_symlink_inputs(tmp_path):
    source = tmp_path / "source.pdf"
    make_sample(source)
    link = tmp_path / "linked.pdf"
    link.symlink_to(source)
    for path in (source, link):
        result = _cli("inspect", str(path), "--json")
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["source"]["page_count"] == 3


def _chunked_read(monkeypatch, chunk: int = 3) -> list[tuple[int, int]]:
    """Make `os.read` return at most `chunk` bytes per call and record the requests."""
    real_read = os.read
    calls: list[tuple[int, int]] = []

    def short_read(descriptor: int, size: int) -> bytes:
        calls.append((descriptor, size))
        return real_read(descriptor, min(size, chunk))

    monkeypatch.setattr(os, "read", short_read)
    return calls


def test_short_reads_are_accumulated(tmp_path, monkeypatch):
    path = tmp_path / "input.pdf"
    payload = b"0123456789abcdef" * 4
    path.write_bytes(payload)
    calls = _chunked_read(monkeypatch)

    assert pdf_io._snapshot(path) == payload
    # The single short reads are looped until EOF; one read never sees the whole payload.
    assert len(calls) >= 2


@pytest.mark.parametrize("read_source", [pdf_io._snapshot, source_sha256])
def test_growth_after_fstat_with_short_reads_is_rejected(tmp_path, monkeypatch, read_source):
    monkeypatch.setattr(pdf_io, "MAX_INPUT_BYTES", 16)
    path = tmp_path / "input.pdf"
    path.write_bytes(b"x" * 16)
    calls = _chunked_read(monkeypatch, chunk=4)
    short_read = os.read

    def grow_on_first_read(fd, size):
        if not calls:
            with path.open("ab") as stream:
                stream.write(b"growing source")
        return short_read(fd, size)

    monkeypatch.setattr(os, "read", grow_on_first_read)
    with pytest.raises(CaptureError, match="Input must contain") as rejected:
        read_source(path)
    assert rejected.value.code == "INPUT_REJECTED"
    assert len(calls) == 5 and calls[-1][1] == 1  # read only the first excess byte


def test_source_hash_streams_and_rejects_known_oversize_before_reading(tmp_path, monkeypatch):
    path = tmp_path / "one-source.pdf"
    payload = b"abcd" * (512 * 1024)
    path.write_bytes(payload)
    real_read = os.read
    requests = []

    def record_read(descriptor, size):
        requests.append(size)
        return real_read(descriptor, size)

    monkeypatch.setattr(os, "read", record_read)
    assert source_sha256(path) == hashlib.sha256(payload).hexdigest()
    assert len(requests) > 1 and max(requests) < len(payload)
    requests.clear()
    monkeypatch.setattr(pdf_io, "MAX_INPUT_BYTES", len(payload) - 1)
    with pytest.raises(CaptureError) as error:
        source_sha256(path)
    assert error.value.code == "INPUT_REJECTED" and requests == []


def test_directory_input_rejected_without_descriptor_leak(tmp_path):
    if not Path("/proc/self/fd").is_dir():
        pytest.skip("/proc/self/fd is unavailable")
    directory = tmp_path / "input-dir"
    directory.mkdir()

    with pytest.raises(CaptureError, match="regular file"):
        pdf_io._snapshot(directory)
    baseline = len(os.listdir("/proc/self/fd"))
    for _ in range(8):
        with pytest.raises(CaptureError, match="regular file"):
            pdf_io._snapshot(directory)
    assert len(os.listdir("/proc/self/fd")) == baseline


def test_input_size_limit(tmp_path, monkeypatch):
    path = tmp_path / "input.pdf"
    monkeypatch.setattr(pdf_io, "MAX_INPUT_BYTES", 16)
    path.write_bytes(b"x" * 16)
    assert len(pdf_io._snapshot(path)) == 16
    path.write_bytes(b"x" * 17)
    with pytest.raises(CaptureError, match="Input must contain"):
        pdf_io._snapshot(path)
