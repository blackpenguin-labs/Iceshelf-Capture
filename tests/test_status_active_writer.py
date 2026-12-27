"""Status while a writer is active: never a terminal answer except a proven ``complete`` (#77)."""

import errno
import fcntl
import os
import shutil
import subprocess
import sys
from contextlib import nullcontext

import pytest
from batch_helpers import make_input, make_plan

from iceshelf_capture import journal, status
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.journal import LOCK_NAME, journal_path
from iceshelf_capture.status import run_status


class Paused:
    """One Apply, stopped after every file-system step while it holds the run lock."""

    def __init__(self, root):
        self.output, self.copies, self.seen = root / "run", [], []
        sources = [make_input(root / f"{name}.pdf", name, 1) for name in "ab"]
        plan = make_plan(sources, [[(1, 1, 0, False)], [(2, 1, 0, False)]])
        self.inside = False
        with pytest.MonkeyPatch.context() as patch:
            for name in ("open", "write", "link", "unlink", "close"):
                patch.setattr(os, name, self.stopping(getattr(os, name)))
            apply_batch_plan(plan, sources, self.output)
        self.copies.append(shutil.copytree(self.output, root / "finished"))
        self.root = root

    def stopping(self, function):
        def stopped(*args, **kwargs):
            result = function(*args, **kwargs)
            if not self.inside:
                self.inside = True
                try:
                    if not journal.writer_active(self.output):
                        return result
                    copy = self.output.parent / f"step-{len(self.copies):03}"
                    self.copies.append(shutil.copytree(self.output, copy))
                    self.seen.append(run_status(self.output))
                    assert {p.name for p in self.output.rglob("*")} == {
                        p.name for p in copy.rglob("*")
                    }
                finally:
                    self.inside = False
            return result

        return stopped


@pytest.fixture(scope="module")
def paused(tmp_path_factory):
    return Paused(tmp_path_factory.mktemp("paused"))


def replay(copy, live):
    """Bring the live run to a later step of the writer; its lock file stays the same file."""
    names = {p.relative_to(copy) for p in copy.rglob("*") if p.is_file()}
    for path in [p for p in live.rglob("*") if p.is_file()]:
        if path.relative_to(live) not in names:
            path.unlink()
    for name in names:
        if name.name != LOCK_NAME:
            (live / name).write_bytes((copy / name).read_bytes())


def test_a_paused_writer_never_looks_blocked(paused):
    assert len(paused.seen) > 50
    assert {(s.state, s.reason) for s in paused.seen} == {
        ("resumable", "writer_active"),
        ("resumable", None),
        ("complete", None),
    }
    assert run_status(paused.output).state == "complete"


@pytest.mark.parametrize("ahead", [1, 2, 5, None])
def test_a_writer_that_goes_on_during_the_inspection_never_looks_blocked(
    paused, tmp_path, monkeypatch, ahead
):
    """The journal is read, then the writer goes on, then the directory is reviewed."""
    read, steps = status.read_journal, paused.copies
    started = next(n for n, copy in enumerate(steps) if b"started" in _journal(copy))
    for number in range(started, len(steps) - 1):
        after = steps[-1] if ahead is None else steps[min(number + ahead, len(steps) - 1)]
        live = shutil.copytree(steps[number], tmp_path / f"run-{number}")
        pending = [after]

        def read_then_go_on(directory, pending=pending):
            state = read(directory)
            if pending:
                replay(pending.pop(), directory)
            return state

        monkeypatch.setattr(status, "read_journal", read_then_go_on)
        # A writer that went on to the end has also released its lock.
        with nullcontext() if after is steps[-1] else journal.writer_lock(live):
            result = run_status(live)
        assert result.state in ("resumable", "complete"), (number, result)
        if after is steps[-1]:
            assert result.state == "complete"


def _journal(directory):
    path = journal_path(directory)
    return path.read_bytes() if path.exists() else b""


def test_a_writer_that_never_pauses_is_named(paused, tmp_path, monkeypatch):
    live = shutil.copytree(paused.copies[-2], tmp_path / "run")
    (live / "foreign.txt").write_text("x")
    read = status.read_journal

    def read_then_append(directory):
        state = read(directory)
        with journal_path(directory).open("ab") as stream:
            stream.write(b"\n")
        return state

    monkeypatch.setattr(status, "read_journal", read_then_append)
    result = run_status(live)
    assert (result.state, result.reason) == ("resumable", "writer_active")


@pytest.mark.parametrize("step", [0, 0.5, 1])
def test_a_foreign_file_without_a_writer_is_blocked_at_once(paused, tmp_path, step):
    copies = [copy for copy in paused.copies if b"started" in _journal(copy)]
    live = shutil.copytree(copies[int(step * (len(copies) - 1))], tmp_path / "run")
    (live / "foreign.txt").write_text("x")
    before = sorted(live.rglob("*"))
    result = run_status(live)
    assert (result.state, result.reason) in (
        ("blocked", "unexpected_file"),
        ("blocked", "complete_invalid"),
    )
    assert sorted(live.rglob("*")) == before
    with journal.writer_lock(live):
        assert run_status(live).reason == "writer_active"
    assert run_status(live) == result


def test_status_without_a_lock_file_creates_none(tmp_path):
    (tmp_path / ".spcap").mkdir()
    assert run_status(tmp_path).reason == "journal_missing"
    assert list((tmp_path / ".spcap").iterdir()) == []


def test_a_lock_that_is_not_a_plain_file_is_not_followed(tmp_path):
    (tmp_path / ".spcap").mkdir()
    foreign = tmp_path / "foreign.lock"
    foreign.touch()
    (tmp_path / ".spcap" / LOCK_NAME).symlink_to(foreign)
    with foreign.open("r+b") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        assert run_status(tmp_path).state == "blocked"


def test_a_status_that_pauses_at_any_moment_never_stops_a_starting_writer(tmp_path, monkeypatch):
    """Looking at the lock takes no lock, so a writer that starts then is never RUN_BUSY."""
    with journal.writer_lock(tmp_path):
        pass
    started, inside = [], []

    def pausing(function):
        def paused(*args, **kwargs):
            result = function(*args, **kwargs)
            if not inside:
                inside.append(function)
                with journal.writer_lock(tmp_path):
                    started.append(function)
                inside.clear()
            return result

        return paused

    with monkeypatch.context() as patch:
        for module, name in ((os, "open"), (os, "fstat"), (fcntl, "flock"), (fcntl, "fcntl")):
            patch.setattr(module, name, pausing(getattr(module, name)))
        assert journal.writer_active(tmp_path) is False
    assert len(started) >= 3


def test_a_second_writer_is_refused_without_a_pause(tmp_path, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda _: pytest.fail("waited"))
    with journal.writer_lock(tmp_path):
        assert journal.writer_active(tmp_path)
        with pytest.raises(CaptureError) as caught, journal.writer_lock(tmp_path):
            pass
        assert caught.value.code == "RUN_BUSY"
        assert journal.writer_active(tmp_path)
    assert not journal.writer_active(tmp_path)


FOREIGN = """
import fcntl, sys
with open(sys.argv[1], "r+b") as stream:
    fcntl.lockf(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    print("locked", flush=True)
    sys.stdin.read()
"""


def test_a_record_lock_of_another_program_is_not_a_writer(tmp_path):
    """Only the lock of a Capture writer counts, and a writer that could not show it stops."""
    with journal.writer_lock(tmp_path):
        pass
    command = [sys.executable, "-I", "-c", FOREIGN, tmp_path / ".spcap" / LOCK_NAME]
    pipes = {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE}
    with subprocess.Popen(command, **pipes) as foreign:
        assert foreign.stdout.readline() == b"locked\n"
        assert not journal.writer_active(tmp_path)
        assert run_status(tmp_path).state == "blocked"
        with pytest.raises(CaptureError) as caught, journal.writer_lock(tmp_path):
            pass
        assert caught.value.code == "RUN_BUSY"
        foreign.stdin.close()
    with journal.writer_lock(tmp_path):
        assert journal.writer_active(tmp_path)


def test_a_writer_that_cannot_show_itself_for_the_moment_does_not_start(tmp_path, monkeypatch):
    def exhausted(*_):
        raise OSError(errno.ENOLCK, "No locks available")

    monkeypatch.setattr(fcntl, "fcntl", exhausted)
    with pytest.raises(OSError) as caught, journal.writer_lock(tmp_path):
        pytest.fail("started")
    assert caught.value.errno == errno.ENOLCK


def test_a_file_system_without_these_locks_still_has_one_writer(tmp_path, monkeypatch):
    def unsupported(*_):
        raise OSError(errno.EINVAL, "Invalid argument")

    monkeypatch.setattr(fcntl, "fcntl", unsupported)
    with journal.writer_lock(tmp_path):
        assert not journal.writer_active(tmp_path)
        with pytest.raises(CaptureError) as caught, journal.writer_lock(tmp_path):
            pass
        assert caught.value.code == "RUN_BUSY"
