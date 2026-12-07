"""Watch loop (inotify and polling) and the intake CLI."""

import json
import os
import signal
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest
from intake_helpers import PDF, make_dirs, put, put_batch
from typer.testing import CliRunner

from iceshelf_capture import inotify_linux
from iceshelf_capture.cli import app
from iceshelf_capture.intake_store import list_intakes
from iceshelf_capture.watch import watch
from tests.prerequisite_helpers import skip_or_fail

runner = CliRunner()


def unavailable(spool):
    raise inotify_linux.InotifyUnavailable


class Watcher:
    """Run ``watch`` in a thread and collect its reports."""

    def __init__(self, spool, store, **options):
        self.reports = []
        self.stop = threading.Event()
        self.error = None
        options.setdefault("min_age", 0.0)
        options.setdefault("interval", 30.0)

        def target():
            try:
                watch(spool, store, stop=self.stop, on_report=self.reports.append, **options)
            except BaseException as exc:  # reported by the test
                self.error = exc

        self.thread = threading.Thread(target=target, daemon=True)

    def __enter__(self):
        self.thread.start()
        self.wait(lambda: self.reports)
        return self

    def __exit__(self, *exc_info):
        self.stop.set()
        self.thread.join(timeout=15)
        assert not self.thread.is_alive() and self.error is None

    def wait(self, condition, timeout=15.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(0.02)
        raise AssertionError("timed out waiting for the watch loop")

    def acknowledged(self):
        return [e.source for report in self.reports for e in report.acknowledged]


@pytest.fixture
def inotify_or_skip(tmp_path):
    try:
        inotify_linux.open_notifier(tmp_path).close()
    except inotify_linux.InotifyUnavailable:
        skip_or_fail("inotify is unavailable on this filesystem")


def test_inotify_wakes_the_loop_long_before_the_interval(tmp_path, inotify_or_skip, capsys):
    spool, store = make_dirs(tmp_path)
    with Watcher(spool, store, interval=60.0) as watcher:
        put(spool, "dropped.pdf")
        watcher.wait(lambda: "dropped.pdf" in watcher.acknowledged())
    assert len(list_intakes(store)) == 1
    assert "polling" not in capsys.readouterr().err


def test_inotify_watches_a_waiting_batch_directory(tmp_path, inotify_or_skip, monkeypatch):
    spool, store = make_dirs(tmp_path)
    ready = threading.Event()
    sync = inotify_linux.Notifier.sync_batches

    def sync_batches(notifier, names):
        added = sync(notifier, names)
        if "batch" in notifier._batches:
            ready.set()
        return added

    monkeypatch.setattr(inotify_linux.Notifier, "sync_batches", sync_batches)
    with Watcher(spool, store, interval=60.0) as watcher:
        put_batch(spool, "batch", {"a.bin": b"1"}, marker=False)
        watcher.wait(lambda: any(r.waiting for r in watcher.reports))
        assert ready.wait(15), "Batch watch was not installed"
        manifest = json.dumps({"schema_version": "intake/1", "files": [{"name": "a.bin"}]})
        (spool / "batch" / "intake.json").write_text(manifest)
        watcher.wait(lambda: "batch" in watcher.acknowledged())


def test_polling_fallback_warns_once_and_still_ingests(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(inotify_linux, "open_notifier", unavailable)
    spool, store = make_dirs(tmp_path)
    with Watcher(spool, store, interval=0.2) as watcher:
        put(spool, "polled.pdf")
        watcher.wait(lambda: "polled.pdf" in watcher.acknowledged())
    err = capsys.readouterr().err
    assert err.count("inotify is unavailable") == 1 and "polling every 0.2 s" in err


def test_settling_files_are_retried_without_events(tmp_path, monkeypatch):
    monkeypatch.setattr(inotify_linux, "open_notifier", unavailable)
    spool, store = make_dirs(tmp_path)
    put(spool, "young.pdf")
    from iceshelf_capture import ingest as ingest_module

    info = (spool / "young.pdf").stat()
    now = max(info.st_mtime_ns, info.st_ctime_ns)
    monkeypatch.setattr(ingest_module, "time", SimpleNamespace(time_ns=lambda: now))
    with Watcher(spool, store, interval=30.0, min_age=1.2) as watcher:
        assert watcher.reports[0].waiting[0].reason == "settling"
        now += 2_000_000_000
        watcher.wait(lambda: "young.pdf" in watcher.acknowledged())


def test_invalid_interval_is_rejected(tmp_path):
    spool, store = make_dirs(tmp_path)
    with pytest.raises(ValueError, match="interval"):
        watch(spool, store, interval=0)


def test_ingest_cli_prints_one_json_report(tmp_path):
    spool, store = make_dirs(tmp_path)
    put(spool, "scan.pdf")
    put_batch(spool, "bad", {"a.bin": b"1"}, manifest=b"{not json")
    (spool / "link").symlink_to(spool / "scan.pdf")
    result = runner.invoke(app, ["ingest", str(spool), "--store", str(store), "--min-age", "0"])
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert list(report) == ["secured", "acknowledged", "waiting", "blocked", "unacknowledged"]
    assert [e["source"] for e in report["secured"]] == ["scan.pdf"]
    assert report["acknowledged"] == report["secured"] and report["waiting"] == []
    assert report["blocked"] == [
        {"source": "bad", "reason": "invalid_manifest"},
        {"source": "link", "reason": "unsafe_entry"},
    ]
    assert report["unacknowledged"] == []
    # Reasons are fixed codes: no validation or exception text leaks into the output.
    assert "alidation" not in result.stdout and "JSON" not in result.stdout


def test_ingest_cli_errors_use_the_existing_error_path(tmp_path):
    spool, _ = make_dirs(tmp_path)
    result = runner.invoke(app, ["ingest", str(spool), "--store", str(spool / "inside")])
    assert result.exit_code == 1 and "Error:" in result.stderr and result.stdout == ""
    missing = runner.invoke(app, ["ingest", str(tmp_path / "none"), "--store", str(tmp_path / "s")])
    assert missing.exit_code == 1 and "Error:" in missing.stderr
    negative = runner.invoke(app, ["ingest", str(spool), "--store", "s", "--min-age", "-1"])
    assert negative.exit_code == 2


def test_watch_cli_prints_changed_rounds_and_stops_on_sigterm(tmp_path):
    spool, store = make_dirs(tmp_path)
    code = "from iceshelf_capture.cli import app; app()"
    process = subprocess.Popen(
        [sys.executable, "-c", code, "watch", str(spool), "--store", str(store)]
        + ["--interval", "0.3", "--min-age", "0"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=dict(os.environ),
    )
    try:
        put(spool, "cli.pdf")
        line = process.stdout.readline()
        assert [e["source"] for e in json.loads(line)["acknowledged"]] == ["cli.pdf"]
        process.send_signal(signal.SIGTERM)
        assert process.wait(timeout=15) == 0
    finally:
        if process.poll() is None:
            process.kill()
        process.communicate()
    assert (
        PDF == (spool / "acknowledged" / list_intakes(store)[0].intake_id / "cli.pdf").read_bytes()
    )


def test_idle_watch_does_not_wake_itself(tmp_path, inotify_or_skip, monkeypatch):
    spool, store = make_dirs(tmp_path)
    ready = threading.Event()
    wait = inotify_linux.Notifier.wait

    def waiting(notifier, timeout):
        ready.set()
        return wait(notifier, timeout)

    monkeypatch.setattr(inotify_linux.Notifier, "wait", waiting)
    with Watcher(spool, store, interval=60.0) as watcher:
        assert ready.wait(15), "Watcher did not enter its idle wait"
        # This is the observation window, not a startup synchronization sleep.
        time.sleep(3.0)
        assert len(watcher.reports) <= 2
