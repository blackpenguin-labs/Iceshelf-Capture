"""Published data is bound to the artifact verified by resume preflight."""

import dataclasses
import os
import signal

import pytest

from iceshelf_capture import resume
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.journal import JournalState, Published, Started
from iceshelf_capture.publication import sha256
from iceshelf_capture.resume import Run


def checked_run(tmp_path):
    data = b"original artifact"
    (tmp_path / "result.pdf").write_bytes(data)
    start = Started(
        plan_schema="plan/3",
        plan_digest="1" * 64,
        input_sha256=("2" * 64,),
        engine_versions={},
        isolation="strict",
        limits={},
        artifacts=("result.pdf",),
    )
    record = Published(name="result.pdf", sha256=sha256(data))
    run = Run(tmp_path, start, JournalState(started=start, published={"result.pdf": record}))
    run.check({"result.pdf"})
    return run, data


def test_checked_and_unpublished_data(tmp_path):
    run, data = checked_run(tmp_path)
    assert run.data("result.pdf") == data
    assert run.data("other.pdf") is None


@pytest.mark.parametrize("replacement", ["file", "symlink", "fifo", "missing"])
def test_replacement_after_check_is_refused(tmp_path, replacement):
    run, _ = checked_run(tmp_path)
    path = tmp_path / "result.pdf"
    path.unlink()
    if replacement == "file":
        path.write_bytes(b"changed")
    elif replacement == "symlink":
        target = tmp_path / "target"
        target.write_bytes(b"changed")
        path.symlink_to(target)
    elif replacement == "fifo":
        os.mkfifo(path)

    def timeout(signum, frame):
        raise TimeoutError("FIFO read blocked")

    previous = signal.signal(signal.SIGALRM, timeout)
    signal.alarm(3)
    try:
        with pytest.raises(
            CaptureError, match="Resume blocked: a published artifact is missing or changed\\."
        ):
            run.data("result.pdf")
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


def test_artifact_over_the_size_bound_is_refused(tmp_path, monkeypatch):
    run, data = checked_run(tmp_path)
    small = dataclasses.replace(resume.DEFAULT_LIMITS, file_size_bytes=len(data) - 1)
    monkeypatch.setattr(resume, "DEFAULT_LIMITS", small)
    with pytest.raises(CaptureError, match="missing or changed"):
        run.data("result.pdf")
