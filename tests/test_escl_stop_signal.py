"""SIGINT and SIGTERM during escl-pull: every created job gets exactly one DELETE (#67).

The signals are real and go to the main thread, as the kernel delivers them to the CLI.
"""

from __future__ import annotations

import errno
import json
import signal
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
from typer.testing import CliRunner

from iceshelf_capture import escl_protocol
from iceshelf_capture import escl_pull as pull_module
from iceshelf_capture.cli import app
from iceshelf_capture.escl_protocol import (
    JOB_MAY_REMAIN,
    Client,
    Interrupted,
    ProtocolError,
    StopSignals,
)
from tests import escl_sim
from tests.escl_sim import EsclSimulator, e1_one_sheet
from tests.escl_sim_scenarios import blocking_next_document

ERROR = "Job interrupted by SIGTERM."


@pytest.fixture
def roots(tmp_path: Path) -> tuple[Path, Path]:
    spool, state = tmp_path / "spool", tmp_path / "state"
    spool.mkdir()
    state.mkdir(mode=0o700)
    return spool, state


def stop_main_thread() -> None:
    signal.pthread_kill(threading.main_thread().ident, signal.SIGTERM)


def pull(sim: EsclSimulator, roots, *options: str) -> dict:
    """One CLI run; the stop signals are deliverable again and unhandled afterwards."""
    before = signal.pthread_sigmask(signal.SIG_BLOCK, ())
    result = CliRunner().invoke(
        app,
        [
            "escl-pull",
            sim.url,
            str(roots[0]),
            "--state",
            str(roots[1]),
            "--pin",
            sim.tls.fingerprint_sha256,
            "--isolation",
            "limits-only",
            "--poll-interval",
            "0.005",
            *options,
        ],
    )
    assert signal.pthread_sigmask(signal.SIG_BLOCK, ()) == before
    report = json.loads(result.stdout)
    assert result.exit_code == (4 if report["outcome"] == "failed" else result.exit_code)
    return report


def methods(sim: EsclSimulator) -> list[str]:
    return [r.method for r in sim.requests if r.method != "GET"]


def signal_during(monkeypatch, name: str, *, answer_first: bool, delay: float = 0.0) -> None:
    """The device sends the signal while it handles its first ``name`` request."""
    handle = getattr(escl_sim.EsclRequestHandler, name)
    sent = []

    def handler(self):
        if answer_first:
            handle(self)
        if not sent:
            sent.append(name)
            stop_main_thread()
            time.sleep(delay)
        if not answer_first:
            handle(self)

    monkeypatch.setattr(escl_sim.EsclRequestHandler, name, handler)


def signal_while_closing(monkeypatch, method: str) -> None:
    """The signal arrives after the answer to ``method``, before its connection is closed."""
    request = Client.request

    @contextmanager
    def requested(client, verb, *args, **kwargs):
        with request(client, verb, *args, **kwargs) as response:
            yield response
            if verb == method:
                signal.raise_signal(signal.SIGTERM)

    monkeypatch.setattr(Client, "request", requested)


@pytest.mark.parametrize("name", ["do_POST", "do_DELETE"])
@pytest.mark.parametrize("answer_first", [False, True])
def test_a_signal_while_the_device_handles_the_request(
    roots, tls_material, monkeypatch, name, answer_first
):
    signal_during(monkeypatch, name, answer_first=answer_first, delay=0.1)
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        report = pull(sim, roots)
        assert methods(sim) == ["POST", "DELETE"]
    assert (report["outcome"], report["error"]) == ("failed", ERROR)
    assert list(roots[0].iterdir()) == []


@pytest.mark.parametrize("method", ["POST", "DELETE"])
def test_a_signal_while_the_answered_request_is_closed(roots, tls_material, monkeypatch, method):
    signal_while_closing(monkeypatch, method)
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        report = pull(sim, roots)
        assert methods(sim) == ["POST", "DELETE"]
    assert (report["outcome"], report["error"]) == ("failed", ERROR)
    assert list(roots[0].iterdir()) == []


def test_a_signal_during_the_download_ends_it_at_once(roots, tls_material, monkeypatch):
    with EsclSimulator(blocking_next_document(delay=5), tls_material) as sim:

        def stop_when_downloading():
            while not any(r.path.endswith("/NextDocument") for r in sim.requests):
                time.sleep(0.01)
            stop_main_thread()

        sender = threading.Thread(target=stop_when_downloading, daemon=True)
        sender.start()
        started = time.monotonic()
        report = pull(sim, roots)
        assert time.monotonic() - started < 4
        assert methods(sim) == ["POST", "DELETE"]
    assert (report["outcome"], report["error"]) == ("failed", ERROR)


def test_a_signal_outranks_the_reason_of_the_download(roots, tls_material, monkeypatch):
    """A job that also failed for its size is not reported as an ordinary quarantine."""
    monkeypatch.setattr(pull_module, "MAX_JOB_BYTES", 16)
    signal_during(monkeypatch, "do_DELETE", answer_first=False)
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        report = pull(sim, roots)
        assert methods(sim) == ["POST", "DELETE"]
    assert (report["outcome"], report["error"]) == ("failed", ERROR)


@pytest.mark.parametrize("name", ["do_POST", "do_DELETE"])
def test_a_refused_delete_does_not_replace_the_signal(roots, tls_material, monkeypatch, name):
    signal_during(monkeypatch, name, answer_first=False)
    scenario = e1_one_sheet()
    scenario.delete_status = 500
    with EsclSimulator(scenario, tls_material) as sim:
        report = pull(sim, roots)
        assert methods(sim) == ["POST", "DELETE"]
    assert (report["outcome"], report["error"]) == ("failed", ERROR)


@pytest.mark.parametrize("stopped", [False, True])
@pytest.mark.parametrize("failure", [ProtocolError("closing failed"), OSError(5, "I/O error")])
def test_a_job_with_a_valid_answer_is_deleted_although_closing_it_fails(
    roots, tls_material, monkeypatch, failure, stopped
):
    """The job URL is known, so nothing may keep the DELETE from being sent."""
    request = Client.request

    @contextmanager
    def requested(client, verb, *args, **kwargs):
        with request(client, verb, *args, **kwargs) as response:
            yield response
        if verb == "POST":
            if stopped:
                stop_main_thread()
            raise failure

    monkeypatch.setattr(Client, "request", requested)
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        report = pull(sim, roots)
        assert methods(sim) == ["POST", "DELETE"]
    expected = ("failed", ERROR) if stopped else ("promoted", None)
    assert (report["outcome"], report["error"]) == expected


def test_a_signal_outranks_a_file_that_should_not_be_in_staging(roots, tls_material, monkeypatch):
    signal_during(monkeypatch, "do_DELETE", answer_first=False)
    listed = pull_module.list_directory
    monkeypatch.setattr(pull_module, "list_directory", lambda fd: [*listed(fd)][:0])
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        report = pull(sim, roots)
        assert methods(sim) == ["POST", "DELETE"]
    assert (report["outcome"], report["error"]) == ("failed", ERROR)


def test_a_failed_quarantine_is_reported_after_the_signal(roots, tls_material, monkeypatch):
    def refuse(*_args, **_kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(pull_module.Handover, "quarantine_file", refuse)
    signal_during(monkeypatch, "do_DELETE", answer_first=False)
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        report = pull(sim, roots)
        assert methods(sim) == ["POST", "DELETE"]
    assert (report["outcome"], report["reason"]) == ("failed", "transport_error")
    assert report["error"].startswith(f"{ERROR} Document handover or quarantine failed: ")


def test_a_signal_during_a_create_without_an_answer_keeps_the_warning(
    roots, tls_material, monkeypatch
):
    signal_during(monkeypatch, "do_POST", answer_first=False, delay=1)
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        report = pull(sim, roots, "--timeout", "0.4")
        assert "DELETE" not in methods(sim)
    assert (report["outcome"], report["error"]) == ("failed", f"{ERROR} {JOB_MAY_REMAIN}")


def test_a_signal_ends_the_wait_between_two_create_attempts(roots, tls_material, monkeypatch):
    signal_during(monkeypatch, "do_POST", answer_first=True)
    scenario = e1_one_sheet()
    scenario.create_job_status = 503
    scenario.create_job_headers = {"Retry-After": "2"}
    with EsclSimulator(scenario, tls_material) as sim:
        started = time.monotonic()
        report = pull(sim, roots)
        assert time.monotonic() - started < 1.5
        assert methods(sim) == ["POST"]
    assert (report["outcome"], report["error"]) == ("failed", ERROR)


def test_a_signal_before_the_deadline_timer_starts_is_reported(roots, tls_material, monkeypatch):
    start = threading.Thread.start

    def stopped_start(thread):
        if isinstance(thread, threading.Timer):
            monkeypatch.setattr(threading.Thread, "start", start)
            raise Interrupted(ERROR)
        start(thread)

    monkeypatch.setattr(threading.Thread, "start", stopped_start)
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        report = pull(sim, roots)
        assert methods(sim) == []
    assert (report["outcome"], report["error"]) == ("failed", ERROR)


def interrupt(*_args):
    raise Interrupted(ERROR)


def test_a_signal_while_a_value_is_read_is_not_taken_for_an_invalid_value(monkeypatch):
    """``Interrupted`` is a ``ValueError``, which reading a job URL or a date also raises."""
    client = Client("https://127.0.0.1", "a" * 64)
    monkeypatch.setattr(escl_protocol, "urljoin", interrupt)
    with pytest.raises(Interrupted):
        client.job_path("/eSCL/ScanJobs/id")
    monkeypatch.setattr(escl_protocol, "parsedate_to_datetime", interrupt)
    with pytest.raises(Interrupted):
        escl_protocol._retry_after("Sun, 27 Dec 2026 11:00:00 GMT")


@pytest.mark.parametrize(
    ("value", "low", "high"),
    [("3", 3, 3), ("Thu, 01 Jan 2099 00:00:00 GMT", 10**9, 10**10), ("soon", 0.1, 0.1)],
)
def test_the_pause_that_a_busy_device_names(value, low, high):
    assert low <= escl_protocol._retry_after(value) <= high


def test_a_signal_that_arrives_as_the_block_begins_leaves_the_mask_unchanged(monkeypatch):
    mask = signal.pthread_sigmask
    calls = []

    def interrupted_mask(how, signals):
        previous = mask(how, signals)
        calls.append(how)
        if len(calls) == 2:
            interrupt()
        return previous

    before = mask(signal.SIG_BLOCK, ())
    monkeypatch.setattr(signal, "pthread_sigmask", interrupted_mask)
    with pytest.raises(Interrupted), StopSignals():
        pytest.fail("the block must not start")
    assert mask(signal.SIG_BLOCK, ()) == before
