"""Crash safety (result is the commit point) and signal handling of the queue."""

import json
import signal
import subprocess
import sys
import time
import uuid

import pytest

from iceshelf_capture import escl_queue as queue_module
from tests.escl_queue_helpers import Layout, submit, write_config
from tests.escl_sim import EsclSimulator, blocking_next_document, e1_one_sheet


@pytest.fixture
def lay(tmp_path):
    return Layout(tmp_path)


def marker(lay, request_id, device="office"):
    directory = lay.state / "queue-running"
    directory.mkdir(mode=0o700, exist_ok=True)
    (directory / f"{request_id}.json").write_text(
        json.dumps({"request_id": request_id, "device": device})
    )


def test_marker_without_result_becomes_interrupted_and_is_not_rerun(lay, tls_material):
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        write_config(lay.config, sim)
        request_id = submit(lay.requests)
        marker(lay, request_id)
        lay.run()
        assert not sim.requests
    result = lay.result(request_id)
    assert (result["outcome"], result["code"]) == ("failed", "interrupted")
    assert result["device"] == "office" and result["report"] is None
    assert not list((lay.state / "queue-running").iterdir())
    assert lay.done() == [f"{request_id}.json"]
    assert not lay.batches()


def test_marker_with_result_is_only_cleaned(lay, tls_material):
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        write_config(lay.config, sim)
        request_id = str(uuid.uuid4())
        marker(lay, request_id)
        (lay.results / f"{request_id}.json").write_text('{"sentinel": 1}')
        lay.run()
        assert not sim.requests
    assert lay.result(request_id) == {"sentinel": 1}
    assert not list((lay.state / "queue-running").iterdir())
    assert not lay.seen


def test_crash_after_scan_before_result_is_recorded_not_repeated(lay, tls_material, monkeypatch):
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        write_config(lay.config, sim)
        request_id = submit(lay.requests)

        def crash(self, result):
            raise SystemExit("simulated crash before the result is durable")

        with monkeypatch.context() as patch:
            patch.setattr(queue_module.Queue, "publish", crash)
            with pytest.raises(SystemExit):
                lay.run()
        scans = len([r for r in sim.requests if r.method == "POST"])
        assert scans == 1
        assert not list(lay.results.iterdir())
        assert (lay.requests / f"{request_id}.json").exists()
        assert (lay.state / "queue-running" / f"{request_id}.json").exists()
        assert len(lay.batches()) == 1  # the document was handed over before the crash
        lay.run()
        assert len([r for r in sim.requests if r.method == "POST"]) == 1
    result = lay.result(request_id)
    assert (result["outcome"], result["code"]) == ("failed", "interrupted")
    assert len(lay.batches()) == 1
    assert lay.done() == [f"{request_id}.json"]


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
def test_signal_finishes_current_request_and_stops(lay, tls_material, signum):
    with EsclSimulator(blocking_next_document(delay=0.6), tls_material) as sim:
        write_config(lay.config, sim)
        first = submit(lay.requests, created_at="2026-01-01T00:00:00+00:00")
        second = submit(lay.requests, created_at="2026-01-02T00:00:00+00:00")
        process = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "from iceshelf_capture.cli import app; app()",
                "escl-queue",
                str(lay.requests),
                str(lay.results),
                str(lay.spool),
                "--state",
                str(lay.state),
                "--device-config",
                str(lay.config),
                "--interval",
                "0.05",
                "--poll-interval",
                "0.005",
                "--isolation",
                "limits-only",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            deadline = time.monotonic() + 15
            while not any(r.path.endswith("/NextDocument") for r in sim.requests):
                assert process.poll() is None and time.monotonic() < deadline
                time.sleep(0.01)
            process.send_signal(signum)
            stdout, stderr = process.communicate(timeout=15)
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate()
    assert process.returncode == 0, (stdout, stderr)
    lines = [json.loads(line) for line in stdout.splitlines()]
    assert [(x["request_id"], x["outcome"]) for x in lines] == [(first, "promoted")]
    assert not (lay.results / f"{second}.json").exists()
    assert (lay.requests / f"{second}.json").exists()
    assert lay.done() == [f"{first}.json"]


def test_state_lock_held_by_escl_pull_keeps_the_request_for_later(lay, tls_material):
    from iceshelf_capture.intake_store import exclusive_lock

    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        write_config(lay.config, sim)
        request_id = submit(lay.requests)
        with exclusive_lock(lay.state / "lock", "busy"):
            lay.run()
        assert not sim.requests
        assert not (lay.results / f"{request_id}.json").exists()
        assert (lay.requests / f"{request_id}.json").exists()
        assert not list((lay.state / "queue-running").iterdir())
        lay.run()  # the lock is free now: the request runs once
    assert lay.result(request_id)["outcome"] == "promoted"
    assert len(lay.batches()) == 1


def test_non_file_at_the_result_name_blocks_without_running(lay, tls_material):
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        write_config(lay.config, sim)
        request_id = submit(lay.requests)
        (lay.results / f"{request_id}.json").symlink_to(lay.results / "missing")
        lay.run()
        assert not sim.requests
    assert (lay.requests / f"{request_id}.json").exists()
    assert not lay.batches() and not lay.seen
