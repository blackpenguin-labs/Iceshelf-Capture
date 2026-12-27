"""The running marker outlives a result that could not be published (#60).

A non-file entry (for example a symlink) at RESULTS/<id>.json blocks the publication. The queue
used to clear the marker and archive the request anyway: after a crash the request ran a second
time once the operator had removed the entry, and without a crash a finished scan lost its
answer.
"""

import json
import os
import uuid

import pytest

from iceshelf_capture import escl_queue
from iceshelf_capture.models_escl import EsclReport

DEVICE = {
    "url": "https://127.0.0.1:1/eSCL",
    "pin": "0" * 64,
    "allowed": {"duplex": False, "resolutions": [300], "colors": ["grayscale"]},
}


class Crash(BaseException):
    """Stands in for SIGKILL: not caught by anything, leaves the running marker behind."""


class Setup:
    def __init__(self, tmp_path, monkeypatch):
        self.dirs = {n: tmp_path / n for n in ("requests", "results", "spool", "state")}
        for directory in self.dirs.values():
            directory.mkdir()
        self.config = tmp_path / "devices.json"
        self.config.write_text(
            json.dumps({"schema_version": "escl-devices/1", "devices": {"dev": DEVICE}})
        )
        self.request_id = str(uuid.uuid4())
        (self.dirs["requests"] / f"{self.request_id}.json").write_text(
            json.dumps(
                {
                    "schema_version": "escl-request/1",
                    "request_id": self.request_id,
                    "device": "dev",
                    "options": {"duplex": False, "resolution": 300, "color": "grayscale"},
                    "created_at": "2026-12-26T10:00:00+00:00",
                }
            )
        )
        self.scans = 0
        self.behaviour = lambda: EsclReport(outcome="promoted")
        monkeypatch.setattr(escl_queue, "escl_pull_report", self._scan)

    def _scan(self, *args, **kwargs):
        self.scans += 1
        return self.behaviour()

    @property
    def result(self):
        return self.dirs["results"] / f"{self.request_id}.json"

    def markers(self):
        directory = self.dirs["state"] / escl_queue.MARKERS
        return os.listdir(directory) if directory.is_dir() else []

    def run(self):
        escl_queue.run_queue(*self.dirs.values(), self.config, once=True)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    return Setup(tmp_path, monkeypatch)


def test_control_an_entry_present_before_the_request_blocks_it_without_scanning(setup):
    os.symlink("/nonexistent", setup.result)
    setup.run()
    assert setup.scans == 0
    assert os.listdir(setup.dirs["requests"]) == [f"{setup.request_id}.json"]
    assert setup.markers() == []


def test_an_interrupted_scan_is_never_repeated_after_the_entry_is_cleared(setup):
    def die():
        raise Crash

    setup.behaviour = die
    with pytest.raises(Crash):
        setup.run()
    assert setup.markers() == [f"{setup.request_id}.json"]
    os.symlink("/nonexistent", setup.result)  # a non-file entry holds the result name
    setup.run()
    assert setup.markers() == [f"{setup.request_id}.json"], (
        "the running marker was cleared although no result was published; "
        f"markers now {setup.markers()}"
    )
    os.unlink(setup.result)  # the operator clears the entry
    setup.run()
    assert setup.scans == 1, f"the interrupted request was scanned {setup.scans} times"
    published = json.loads(setup.result.read_text())
    assert (published["outcome"], published["code"]) == ("failed", "interrupted")


def test_an_entry_cleared_right_after_recovery_does_not_start_the_request(setup, monkeypatch):
    def die():
        raise Crash

    setup.behaviour = die
    with pytest.raises(Crash):
        setup.run()
    os.symlink("/nonexistent", setup.result)
    recover = escl_queue.Queue.recover_markers

    def recover_then_clear(queue):
        recover(queue)
        if setup.result.is_symlink():
            os.unlink(setup.result)  # the operator is faster than the rest of the pass

    monkeypatch.setattr(escl_queue.Queue, "recover_markers", recover_then_clear)
    setup.run()
    assert setup.markers() == [f"{setup.request_id}.json"]
    setup.run()
    assert setup.scans == 1
    assert json.loads(setup.result.read_text())["code"] == "interrupted"


def test_a_result_name_taken_during_the_scan_does_not_lose_the_answer(setup):
    def finish_with_blocker():
        os.symlink("/nonexistent", setup.result)
        return EsclReport(outcome="promoted")

    setup.behaviour = finish_with_blocker
    setup.run()
    published = setup.result.is_file() and not setup.result.is_symlink()
    archived = (setup.dirs["requests"] / "done" / f"{setup.request_id}.json").exists()
    assert published or (setup.markers() and not archived), (
        f"scan finished but no result file exists: archived in done/={archived}, "
        f"running marker present={bool(setup.markers())}"
    )


def test_a_rejected_request_waits_when_its_result_name_is_taken(setup, monkeypatch):
    unknown = json.loads((setup.dirs["requests"] / f"{setup.request_id}.json").read_text())
    unknown["device"] = "other"
    (setup.dirs["requests"] / f"{setup.request_id}.json").write_text(json.dumps(unknown))
    monkeypatch.setattr(escl_queue, "_entry", lambda *args: None)  # taken after the pass looked
    os.symlink("/nonexistent", setup.result)
    setup.run()
    assert os.listdir(setup.dirs["requests"]) == [f"{setup.request_id}.json"]
    monkeypatch.undo()
    os.unlink(setup.result)
    setup.run()
    assert json.loads(setup.result.read_text())["code"] == "request_invalid"


def test_a_result_that_was_linked_but_not_synced_is_durable_before_it_counts(setup, monkeypatch):
    """The process dies between the link and the directory sync: a later power loss could still
    take the result away, so the restart syncs it before the marker or the request goes."""
    events = []
    sync, clear, archive = (
        escl_queue._fsync_dir,
        escl_queue.Queue.clear_marker,
        escl_queue.Queue.archive,
    )

    def logged_sync(path):
        if path == setup.dirs["results"]:
            events.append("results synced")
            if len(events) == 1:
                raise Crash
        sync(path)

    monkeypatch.setattr(escl_queue, "_fsync_dir", logged_sync)
    with pytest.raises(Crash):
        setup.run()
    assert setup.result.is_file() and setup.markers()

    def logged(name, call):
        def run(*args):
            events.append(name)
            return call(*args)

        return run

    monkeypatch.setattr(escl_queue.Queue, "clear_marker", logged("marker cleared", clear))
    monkeypatch.setattr(escl_queue.Queue, "archive", logged("request archived", archive))
    events[:] = ["restart"]
    setup.run()
    assert setup.scans == 1
    assert events.index("results synced") < events.index("marker cleared")
    assert events.index("marker cleared") < events.index("request archived")


def test_an_answered_request_without_a_marker_is_archived_after_a_sync(setup, monkeypatch):
    setup.result.write_text("{}")
    events = []
    sync, archive = escl_queue._fsync_dir, escl_queue.Queue.archive
    monkeypatch.setattr(
        escl_queue, "_fsync_dir", lambda path: (events.append(path.name), sync(path))[1]
    )
    monkeypatch.setattr(
        escl_queue.Queue, "archive", lambda *args: (events.append("archived"), archive(*args))[1]
    )
    setup.run()
    assert setup.scans == 0
    assert events.index("results") < events.index("archived")
