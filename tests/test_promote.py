"""Real inotify and synthetic PDFs through the scanner promoter and intake."""

import errno
import json
import os
import threading
import time
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from iceshelf_capture import fs_linux, inotify_linux, promote_move, worker_runner
from iceshelf_capture import promote as promote_module
from iceshelf_capture.cli import app
from iceshelf_capture.errors import CaptureError, IsolationError
from iceshelf_capture.ingest import ingest_once
from iceshelf_capture.intake_store import exclusive_lock, list_intakes
from iceshelf_capture.promote import Promoter, promote, resolve_roots
from iceshelf_capture.publication import sha256
from tests.prerequisite_helpers import skip_or_fail


@pytest.fixture
def roots(tmp_path):
    paths = tuple(tmp_path / name for name in ("staging", "spool", "state"))
    for path in paths:
        path.mkdir()
    try:
        inotify_linux.open_event_reader(paths[0]).close()
    except inotify_linux.InotifyUnavailable:
        skip_or_fail("Real inotify unavailable")
    return paths


@pytest.fixture
def clock(monkeypatch):
    """Advance only the promoter's clock, never thread/subprocess deadlines."""
    now = 1000.0

    def advance(seconds):
        nonlocal now
        now += seconds

    monkeypatch.setattr(
        promote_module, "time", SimpleNamespace(monotonic=lambda: now, time_ns=time.time_ns)
    )
    return advance


def settle(promoter, clock):
    first = promoter.round()
    if first.promoted or first.quarantined:
        return first
    clock(promoter.quiet + 0.01)
    return promoter.round()


def test_valid_pdf_then_intake_preserves_inspected_hash(roots, source, clock):
    staging, spool, state = roots
    data = source.read_bytes()
    with Promoter(*roots, quiet=0.2) as promoter:
        assert not promoter.round().quarantined
        (staging / "scan.pdf").write_bytes(data)
        report = settle(promoter, clock)
        (receipt,) = report.promoted
        assert receipt.sha256 == sha256(data) and receipt.page_count > 0
        batch = spool / receipt.location
        assert set(p.name for p in batch.iterdir()) == {"scan.pdf", "intake.json"}
        assert json.loads((batch / "intake.json").read_bytes())["files"][0]["sha256"] == sha256(
            data
        )
        intake = ingest_once(spool, state.parent / "intake", min_age=0)
        assert len(intake.secured) == 1 and intake.secured == intake.acknowledged
        assert list_intakes(state.parent / "intake")[0].files[0].sha256 == receipt.sha256
    assert len(list((state / "receipts").glob("*.json"))) == 2


def test_changed_promoted_bytes_are_manifest_mismatch(roots, source, clock):
    staging, spool, state = roots
    with Promoter(*roots, quiet=0.2) as promoter:
        (staging / "scan.pdf").write_bytes(source.read_bytes())
        (receipt,) = settle(promoter, clock).promoted
    (spool / receipt.location / "scan.pdf").write_bytes(b"changed")
    report = ingest_once(spool, state.parent / "intake", min_age=0)
    assert [e.reason for e in report.blocked] == ["manifest_mismatch"]
    assert not report.secured


def test_truncated_pdf_is_quarantined(roots, clock):
    staging, spool, state = roots
    with Promoter(*roots, quiet=0.2) as promoter:
        (staging / "bad.pdf").write_bytes(b"%PDF-1.7\ntruncated")
        (receipt,) = settle(promoter, clock).quarantined
    assert receipt.reason == "inspect_failed" and not list(spool.iterdir())
    assert (state / receipt.location).read_bytes() == b"%PDF-1.7\ntruncated"


def test_startup_always_quarantines_unobserved_file(roots, source):
    staging, spool, state = roots
    (staging / "old.pdf").write_bytes(source.read_bytes())
    reports = []
    promote(*roots, once=True, on_report=reports.append)
    assert reports[0].quarantined[0].reason == "unobserved_close"
    assert not list(spool.iterdir())
    location = state / reports[0].quarantined[0].location
    assert location.read_bytes() == source.read_bytes()
    promote(*roots, once=True)
    assert location.exists()  # owner-managed retention


@pytest.mark.parametrize(
    "code", ["ISOLATION_UNAVAILABLE", "WORKER_PROTOCOL", "WORKER_CRASH", "OUTPUT_INVALID"]
)
def test_isolation_failure_moves_nothing(roots, source, monkeypatch, code):
    staging, spool, state = roots

    def fail(*args, **kwargs):
        raise IsolationError(code)

    monkeypatch.setattr(worker_runner, "inventory_snapshot_result", fail)
    with Promoter(*roots, quiet=0) as promoter:
        (staging / "scan.pdf").write_bytes(source.read_bytes())
        with pytest.raises(IsolationError, match=code):
            promoter.round()
    assert (staging / "scan.pdf").exists()
    assert not list(spool.iterdir()) and not list((state / "quarantine").iterdir())


def test_future_mtime(roots, source, clock):
    staging, spool, _ = roots
    with Promoter(*roots, quiet=0.2) as promoter:
        path = staging / "future.pdf"
        path.write_bytes(source.read_bytes())
        future = time.time() + 3600
        os.utime(path, (future, future))
        assert settle(promoter, clock).quarantined[0].reason == "future_mtime"
    assert not list(spool.iterdir())


def test_open_file_pauses_and_abort_delete(roots, source, clock):
    staging, spool, _ = roots
    with Promoter(*roots, quiet=0.2) as promoter:
        path = staging / "scan.pdf"
        with path.open("wb") as stream:
            stream.write(source.read_bytes())
            stream.flush()
            assert promoter.round().waiting == ("scan.pdf",)
            clock(0.25)
            assert not promoter.round().promoted
        promoter.round()
        path.unlink()
        report = promoter.round()
        assert report.withdrawn == 1 and not report.promoted
    assert not list(spool.iterdir())


def test_atomic_arrival_and_rename_away(roots, source, clock):
    staging, spool, _ = roots
    with Promoter(*roots, quiet=0.2) as promoter:
        os.rename(source, staging / "scan.pdf")
        assert settle(promoter, clock).promoted
        (staging / "abort.pdf").write_bytes(b"partial")
        promoter.round()
        os.rename(staging / "abort.pdf", source)
        report = promoter.round()
        assert report.withdrawn == 1 and not report.promoted
    assert len(list(spool.iterdir())) == 1


def test_nonregular_and_in_progress_entries_are_not_touched(roots):
    staging, _, _ = roots
    (staging / "directory").mkdir()
    (staging / "link").symlink_to(staging / "directory")
    os.mkfifo(staging / "pipe")
    (staging / ".hidden").write_bytes(b"x")
    (staging / "x.part").write_bytes(b"x")
    with Promoter(*roots, quiet=0) as promoter:
        report = promoter.round()
    assert report.blocked == ("directory", "link", "pipe")
    assert len(list(staging.iterdir())) == 5


ID = "pr-20261025T000000Z-" + "a" * 16


@pytest.mark.parametrize("where", ["quarantine", "spool", "hidden"])
def test_existing_destinations_never_overwritten(roots, source, monkeypatch, where):
    staging, spool, state = roots
    monkeypatch.setattr("iceshelf_capture.promote.new_id", lambda: ID)
    monkeypatch.setattr(promote_move, "new_id", lambda: ID)
    with Promoter(*roots, quiet=0) as promoter:
        (staging / "scan.pdf").write_bytes(source.read_bytes())
        if where == "quarantine":
            target = state / "quarantine" / (ID + "-scan.pdf")
            target.write_bytes(b"existing")
            promoter.startup_names.add("scan.pdf")
        else:
            target = spool / (("scan-" if where == "spool" else ".spcap-promote-") + ID)
            target.write_bytes(b"existing")
        with pytest.raises(CaptureError):
            promoter.round()
        assert target.read_bytes() == b"existing"
        assert (staging / "scan.pdf").read_bytes() == source.read_bytes()


def test_invalid_roots_and_lock(roots):
    staging, spool, state = roots
    for paths in [
        (staging, staging, state),
        (staging.parent, spool, state),
        (staging / "missing", spool, state),
    ]:
        with pytest.raises(CaptureError):
            resolve_roots(*paths)
    with (
        exclusive_lock(state / "lock", "held"),
        pytest.raises(CaptureError, match="Another promoter"),
    ):
        with Promoter(*roots):
            pass


def test_different_filesystem_fails_before_lock(roots, monkeypatch):
    from pathlib import Path

    real = Path.stat
    state = roots[2]

    def changed(self, *args, **kwargs):
        info = real(self, *args, **kwargs)
        if self == state:
            values = list(info)
            values[2] += 1
            return os.stat_result(values)
        return info

    monkeypatch.setattr(Path, "stat", changed)
    with pytest.raises(CaptureError, match="same filesystem"):
        resolve_roots(*roots)
    assert not (state / "lock").exists()


@pytest.mark.parametrize("failure", ["inotify", "rename", "exdev"])
def test_required_capabilities_fail_closed(roots, source, monkeypatch, failure):
    def fail(*args, **kwargs):
        if failure == "inotify":
            raise inotify_linux.InotifyUnavailable
        if failure == "rename":
            raise fs_linux.RenameNoReplaceUnavailable
        raise OSError(errno.EXDEV, "cross-device")

    if failure == "inotify":
        monkeypatch.setattr(inotify_linux, "open_event_reader", fail)
        with pytest.raises(CaptureError, match="inotify"):
            with Promoter(*roots):
                pass
    else:
        with Promoter(*roots, quiet=0) as promoter:
            (roots[0] / "scan.pdf").write_bytes(source.read_bytes())
            monkeypatch.setattr(fs_linux, "rename_noreplace", fail)
            with pytest.raises(CaptureError, match="no-replace"):
                promoter.round()
        assert (roots[0] / "scan.pdf").exists()


def test_cli_once_json_and_idle_silence(roots):
    staging, spool, state = roots
    arguments = ["promote", str(staging), str(spool), "--state", str(state), "--once"]
    runner = CliRunner()
    assert runner.invoke(app, arguments).stdout == ""
    (staging / "old.pdf").write_bytes(b"old")
    result = runner.invoke(app, arguments)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["quarantined"][0]["reason"] == "unobserved_close"


def test_loop_wakes_for_quiet_expiry_and_stops(roots, source):
    stop, ready = threading.Event(), threading.Event()
    reports, errors = [], []

    def report(value):
        reports.append(value)
        ready.set()
        if value.promoted:
            stop.set()

    def run():
        try:
            promote(*roots, quiet=0.2, interval=60, stop=stop, on_report=report)
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        assert ready.wait(15)
        (roots[0] / "scan.pdf").write_bytes(source.read_bytes())
        thread.join(15)
        assert not thread.is_alive() and not errors
        assert any(r.promoted for r in reports)
    finally:
        stop.set()
        thread.join(15)
