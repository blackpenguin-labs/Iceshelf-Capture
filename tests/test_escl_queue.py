"""File queue in front of escl_pull: outcomes, invalid requests, and strict contracts."""

import json
import os
import stat
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from typer.testing import CliRunner

from iceshelf_capture import __version__
from iceshelf_capture import escl_queue as queue_module
from iceshelf_capture.cli import app
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.intake_store import exclusive_lock
from iceshelf_capture.models_escl import EsclReport
from tests.escl_queue_helpers import Layout, request_body, submit, write_config
from tests.escl_sim import (
    EsclSimulator,
    e1_one_sheet,
    e3_panel_cancel,
    e6_empty_adf,
    images_completed_mismatch,
)


@pytest.fixture
def lay(tmp_path):
    return Layout(tmp_path)


def test_valid_request_promotes_one_batch(lay, tls_material):
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        write_config(lay.config, sim)
        request_id = submit(lay.requests)
        lay.run()
        assert sim.scan_settings.input_source == "Feeder"
        assert sim.requests[-1].method == "DELETE"
    result = lay.result(request_id)
    assert result["schema_version"] == "escl-result/1"
    assert result["outcome"] == "promoted"
    assert result["exit_code"] == 0
    assert result["device"] == "office"
    assert result["smartpaper_capture"] == __version__
    assert result["report"]["schema_version"] == "escl-pull/1"
    assert result["report"]["receipt"]["page_count"] == 1
    mode = stat.S_IMODE(os.stat(lay.results / f"{request_id}.json").st_mode)
    assert mode == 0o640
    (batch,) = lay.batches()
    assert (batch / result["report"]["receipt"]["staging_name"]).read_bytes().startswith(b"%PDF")
    assert lay.done() == [f"{request_id}.json"]
    assert [p.name for p in lay.requests.iterdir()] == ["done"]
    assert not list((lay.state / "queue-running").iterdir())
    assert [r.request_id for r in lay.seen] == [request_id]


def test_cli_once_prints_one_json_line_per_result(lay, tls_material):
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        write_config(lay.config, sim)
        good = submit(lay.requests, created_at="2026-01-01T00:00:00+00:00")
        bad = submit(lay.requests, device="nobody", created_at="2026-01-02T00:00:00+00:00")
        args = [
            "escl-queue",
            str(lay.requests),
            str(lay.results),
            str(lay.spool),
            "--state",
            str(lay.state),
            "--device-config",
            str(lay.config),
            "--once",
            "--poll-interval",
            "0.005",
            "--isolation",
            "limits-only",
        ]
        result = CliRunner().invoke(app, args)
        assert result.exit_code == 0, result.output
        lines = [json.loads(line) for line in result.stdout.splitlines()]
        assert [(x["request_id"], x["outcome"]) for x in lines] == [
            (good, "promoted"),
            (bad, "request_invalid"),
        ]
        with exclusive_lock(lay.state / "queue-lock", "busy"):
            held = CliRunner().invoke(app, args)
        assert held.exit_code == 5
        assert "Another escl-queue" in held.output


@pytest.mark.parametrize(
    "body",
    [
        "not json",
        '{"schema_version": "escl-request/2"}',
        "[]",
        "x" * 70000,
        "",
    ],
)
def test_invalid_file_content_is_rejected_unexecuted(lay, tls_material, body):
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        write_config(lay.config, sim)
        request_id = str(uuid.uuid4())
        (lay.requests / f"{request_id}.json").write_text(body)
        lay.run()
        assert not sim.requests
    result = lay.result(request_id)
    assert (result["outcome"], result["code"]) == ("request_invalid", "request_invalid")
    assert result["report"] is None and result["exit_code"] is None
    assert "x" * 100 not in json.dumps(result)
    assert not lay.batches()
    assert lay.done() == [f"{request_id}.json"]


@pytest.mark.parametrize(
    "overrides",
    [
        {"extra": 1},
        {"schema_version": "escl-request/2"},
        {"device": "Bad Alias"},
        {"device": "other"},
        {"options": {"duplex": False, "resolution": 1200, "color": "grayscale"}},
        {"options": {"duplex": False, "resolution": 300, "color": "sepia"}},
        {"options": {"duplex": "yes", "resolution": 300, "color": "grayscale"}},
        {"options": {"duplex": False, "resolution": 300, "color": "grayscale", "url": "x"}},
        {"options": {"duplex": False, "resolution": 300}},
        {"url": "https://evil.example", "pin": "00" * 32},
        {"created_at": "2026-01-01T00:00:00"},
        {"created_at": "yesterday"},
        {"request_id": "not-a-uuid"},
        {"request_id": str(uuid.uuid4()).upper()},
        {"request_id": str(uuid.uuid4())},
        {"options": {"duplex": False, "resolution": 600, "color": "grayscale"}},
        {"options": {"duplex": False, "resolution": 300, "color": "rgb"}},
        {"options": {"duplex": True, "resolution": 300, "color": "grayscale"}},
    ],
)
def test_invalid_or_disallowed_request_is_never_executed(lay, tls_material, overrides):
    overrides = dict(overrides)
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        write_config(lay.config, sim, duplex=False)
        request_id = str(uuid.uuid4())
        body = request_body(request_id, **overrides)
        (lay.requests / f"{request_id}.json").write_text(json.dumps(body))
        lay.run()
        assert not sim.requests
    result = lay.result(request_id)
    assert result["outcome"] == "request_invalid"
    assert result["code"] == "request_invalid"
    assert "evil.example" not in json.dumps(result)
    assert not lay.batches() and not list(lay.state.glob("downloads/*"))
    assert lay.done() == [f"{request_id}.json"]
    assert not (lay.state / "queue-running").exists()


@pytest.mark.parametrize(
    "scenario,outcome,exit_code,loaded",
    [
        (e6_empty_adf(), "refused", 3, False),
        (e3_panel_cancel(), "no_document", 3, True),
        (images_completed_mismatch(), "quarantined", 2, True),
    ],
)
def test_device_outcomes_map_to_results(lay, tls_material, scenario, outcome, exit_code, loaded):
    if loaded:
        scenario.initial_adf_state = "ScannerAdfLoaded"
    with EsclSimulator(scenario, tls_material) as sim:
        write_config(lay.config, sim)
        request_id = submit(lay.requests)
        lay.run()
    result = lay.result(request_id)
    assert (result["outcome"], result["exit_code"]) == (outcome, exit_code)
    assert result["report"]["outcome"] == outcome
    assert not lay.batches()
    assert lay.done() == [f"{request_id}.json"]


def test_unknown_options_in_config_and_bad_config_fail_before_any_work(lay, tls_material):
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        submit(lay.requests)
        good = write_config(lay.config, sim).read_text()
        document = json.loads(good)
        broken = []
        extra = json.loads(good)
        extra["devices"]["office"]["note"] = "x"
        broken.append(extra)
        plain = json.loads(good)
        plain["devices"]["office"]["url"] = "http://scanner.test"
        broken.append(plain)
        pin = json.loads(good)
        pin["devices"]["office"]["pin"] = "abc"
        broken.append(pin)
        empty = json.loads(good)
        empty["devices"]["office"]["allowed"]["resolutions"] = []
        broken.append(empty)
        broken.append({**document, "schema_version": "escl-devices/3"})
        broken.append({**document, "devices": {}})
        for value in broken:
            lay.config.write_text(json.dumps(value))
            with pytest.raises(CaptureError, match="Invalid device config"):
                lay.run()
        lay.config.write_text("x" * 70000)
        with pytest.raises(CaptureError, match="exceeds"):
            lay.run()
        assert not sim.requests
    assert not list(lay.results.iterdir())
    assert len(list(lay.requests.glob("*.json"))) == 1


def test_symlinked_request_is_rejected_and_target_untouched(lay, tls_material, tmp_path):
    outside = tmp_path / "outside.json"
    request_id = str(uuid.uuid4())
    outside.write_text(json.dumps(request_body(request_id)))
    (lay.requests / f"{request_id}.json").symlink_to(outside)
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        write_config(lay.config, sim)
        lay.run()
        assert not sim.requests
    assert lay.result(request_id)["outcome"] == "request_invalid"
    assert outside.exists() and json.loads(outside.read_text())["request_id"] == request_id
    assert (lay.requests / "done" / f"{request_id}.json").is_symlink()
    assert not lay.batches()


def test_non_regular_dot_temp_and_foreign_names_are_ignored(lay, tls_material):
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        write_config(lay.config, sim)
        ignored = [
            f".{uuid.uuid4()}.json",
            f"{uuid.uuid4()}.json.tmp",
            "notes.txt",
            "has space.json",
            "x" * 100 + ".json",
        ]
        for name in ignored:
            (lay.requests / name).write_text("{}")
        fifo = f"{uuid.uuid4()}.json"
        os.mkfifo(lay.requests / fifo)
        lay.run()
        assert not sim.requests
    assert sorted(p.name for p in lay.requests.iterdir()) == sorted([*ignored, "done"])
    assert stat.S_ISFIFO(os.stat(lay.requests / "done" / fifo).st_mode)
    assert [p.name for p in lay.results.iterdir()] == [fifo]
    assert lay.result(fifo.removesuffix(".json"))["outcome"] == "request_invalid"


def test_existing_result_is_not_rerun_and_not_replaced(lay, tls_material):
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        write_config(lay.config, sim)
        request_id = submit(lay.requests)
        (lay.results / f"{request_id}.json").write_text('{"sentinel": 1}')
        lay.run()
        assert not sim.requests
    assert lay.result(request_id) == {"sentinel": 1}
    assert lay.done() == [f"{request_id}.json"]
    assert not lay.batches() and not lay.seen
    # The same id submitted again keeps both files in done/.
    submit(lay.requests, request_id)
    lay.run()
    assert len(lay.done()) == 2 and lay.result(request_id) == {"sentinel": 1}


def test_processing_order_is_created_at_then_name(lay, tls_material, monkeypatch):
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        write_config(lay.config, sim)
    calls = []

    def fake(url, spool, state, **kwargs):
        calls.append(kwargs["resolution"])
        return EsclReport(outcome="no_document")

    monkeypatch.setattr(queue_module, "escl_pull_report", fake)
    base = datetime(2026, 1, 1, tzinfo=UTC)
    ids = sorted(str(uuid.uuid4()) for _ in range(3))
    # Name order a < b < c, created_at order c < a < b; ties broken by name.
    for request_id, delta, resolution in zip(ids, (1, 2, 0), (200, 300, 100), strict=True):
        submit(
            lay.requests,
            request_id,
            created_at=(base + timedelta(hours=delta)).isoformat(),
            options={"duplex": False, "resolution": resolution, "color": "grayscale"},
        )
    write_config(lay.config, sim, resolutions=(100, 200, 300))
    lay.run()
    assert calls == [100, 200, 300]
    assert [r.request_id for r in lay.seen] == [ids[2], ids[0], ids[1]]


def test_loop_processes_new_requests_and_stops_cleanly(lay, tls_material):
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        write_config(lay.config, sim)
        entered_wait = threading.Event()

        class StopEvent(threading.Event):
            def wait(self, timeout=None):
                entered_wait.set()
                return super().wait(timeout)

        stop = StopEvent()
        worker = threading.Thread(target=lambda: lay.run(once=False, interval=0.05, stop=stop))
        worker.start()
        try:
            assert entered_wait.wait(15)
            request_id = submit(lay.requests)
            deadline = time.monotonic() + 15
            while not (lay.results / f"{request_id}.json").exists():
                assert time.monotonic() < deadline and worker.is_alive()
                time.sleep(0.02)
        finally:
            stop.set()
            worker.join(10)
        assert not worker.is_alive()
    assert lay.result(request_id)["outcome"] == "promoted"
    assert len(lay.batches()) == 1


def test_requires_distinct_existing_directories(lay, tls_material):
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        write_config(lay.config, sim)
    with pytest.raises(CaptureError, match="distinct"):
        queue_module.run_queue(
            lay.requests, lay.requests, lay.spool, lay.state, lay.config, once=True
        )
    with pytest.raises(CaptureError, match="existing directory"):
        queue_module.run_queue(
            lay.requests, lay.results / "missing", lay.spool, lay.state, lay.config, once=True
        )
