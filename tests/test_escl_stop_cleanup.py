"""A stop signal never cuts the cleanup of a request or a download short (#84)."""

import errno
import http.client
import inspect
import signal
import sys
import threading
from contextlib import contextmanager

import pytest

from iceshelf_capture import escl_protocol
from iceshelf_capture import escl_pull as pull_module
from iceshelf_capture.escl_protocol import JOB_MAY_REMAIN, Client, start_helper_thread
from iceshelf_capture.escl_stop import StopRequest, StopRequested
from tests.escl_sim import EsclSimulator, e1_one_sheet
from tests.escl_stop_pull import assert_stopped, pull
from tests.thread_signals import STOP_SIGNALS

pytestmark = pytest.mark.parametrize("signum", STOP_SIGNALS)


@pytest.fixture
def roots(tmp_path):
    spool, state = tmp_path / "spool", tmp_path / "state"
    spool.mkdir()
    state.mkdir(mode=0o700)
    return spool, state


@contextmanager
def signal_at_cleanup(function, signum, ready):
    """Raise the stop signal in the main thread on the first line after ``finally:``, once."""
    code = inspect.unwrap(function).__code__
    lines, start = inspect.getsourcelines(code)
    first = start + 1 + max(i for i, line in enumerate(lines) if line.strip() == "finally:")
    raised = []

    def on_line(_code, number):
        in_main = threading.current_thread() is threading.main_thread()
        if number == first and in_main and not raised and ready():
            raised.append(number)
            signal.raise_signal(signum)

    tool, event = sys.monitoring.DEBUGGER_ID, sys.monitoring.events.LINE
    sys.monitoring.use_tool_id(tool, "stop-signal")
    try:
        sys.monitoring.register_callback(tool, event, on_line)
        sys.monitoring.set_local_events(tool, code, event)
        yield raised
    finally:
        sys.monitoring.free_tool_id(tool)


@contextmanager
def signal_at_line(position, signum):
    """Raise the stop signal at the given line of all Python code the main thread runs."""
    seen = []

    def on_line(_code, number):
        if threading.current_thread() is threading.main_thread():
            seen.append(number)
            if len(seen) == position:
                signal.raise_signal(signum)

    tool, event = sys.monitoring.DEBUGGER_ID, sys.monitoring.events.LINE
    sys.monitoring.use_tool_id(tool, "stop-signal")
    try:
        sys.monitoring.register_callback(tool, event, on_line)
        sys.monitoring.set_events(tool, event)
        yield seen
    finally:
        sys.monitoring.set_events(tool, 0)
        sys.monitoring.free_tool_id(tool)


def test_at_any_line_of_the_wait_for_the_poller(signum):
    """The wait ends with the stop request, never with an error of a broken lock."""
    stopped = 0
    for position in range(1, 500):
        stop, evidence = StopRequest(), pull_module.Evidence(None, "/eSCL/ScanJobs/1", 0.005)
        ended = threading.Timer(0.03, evidence.ended.set)
        before = signal.signal(signum, stop.receive)
        try:
            start_helper_thread(ended)
            with signal_at_line(position, signum) as seen:
                try:
                    evidence.wait_for_poller(stop.interruptible)
                except StopRequested:
                    stopped += 1
        finally:
            signal.signal(signum, before)
            ended.join()
        if stop.message is None:
            assert len(seen) < position
            break
    else:
        pytest.fail("the wait has more lines than expected")
    assert stopped > 5


@pytest.mark.parametrize("stopped", [True, False])
def test_a_job_is_accounted_for_when_no_thread_can_start(
    roots, tls_material, signum, monkeypatch, stopped
):
    """Without its deadline timer no DELETE is sent; the report says the job may remain."""
    start = threading.Thread.start
    refused = []
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:

        def starting(thread):
            in_main = threading.current_thread() is threading.main_thread()
            if in_main and any(r.method == "POST" for r in sim.requests):
                if stopped and not refused:
                    signal.raise_signal(signum)
                refused.append(thread)
                raise RuntimeError("can't start new thread")
            start(thread)

        monkeypatch.setattr(threading.Thread, "start", starting)
        code, report, methods = pull(sim, roots)
    assert len(refused) >= 2 and "DELETE" not in methods
    if stopped:
        assert_stopped(roots, signum, code, report)
    assert (code, report["outcome"], report["reason"]) == (4, "failed", "transport_error")
    assert report["error"].endswith(JOB_MAY_REMAIN)


def test_on_entry_to_the_cleanup_of_a_request(roots, tls_material, signum, monkeypatch):
    timers, connections, closed = [], [], []
    start = escl_protocol.start_helper_thread
    connect = http.client.HTTPSConnection.connect
    close = http.client.HTTPSConnection.close

    def started(thread):
        if isinstance(thread, threading.Timer):
            timers.append(thread)
        start(thread)

    def connected(connection):
        connections.append(connection)
        connect(connection)

    def closing(connection):
        close(connection)
        closed.append(connection)

    monkeypatch.setattr(escl_protocol, "start_helper_thread", started)
    monkeypatch.setattr(http.client.HTTPSConnection, "connect", connected)
    monkeypatch.setattr(http.client.HTTPSConnection, "close", closing)
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:

        def created():
            return any(r.method == "POST" for r in sim.requests)

        with signal_at_cleanup(Client.request, signum, created) as raised:
            code, report, methods = pull(sim, roots)
    assert raised
    assert_stopped(roots, signum, code, report)
    assert methods.count("DELETE") == 1
    assert timers and all(timer.finished.is_set() for timer in timers)
    assert connections and all(connection in closed for connection in connections)


def test_on_entry_to_the_cleanup_of_a_download(roots, tls_material, signum, monkeypatch):
    def full(*args):
        raise OSError(errno.ENOSPC, "synthetic")

    monkeypatch.setattr(pull_module, "rename", full)
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        with signal_at_cleanup(pull_module.download, signum, lambda: True) as raised:
            code, report, methods = pull(sim, roots)
    assert raised
    assert_stopped(roots, signum, code, report)
    assert methods.count("DELETE") == 1
    assert not list((roots[1] / "downloads").iterdir())


@pytest.mark.parametrize("step", ["cancel", "close"])
def test_during_the_cleanup_of_a_request(roots, tls_material, signum, monkeypatch, step):
    """The deadline timer is cancelled and the connection closed when the signal arrives there."""
    threads, connections, closed = [], [], []
    start, connect = escl_protocol.start_helper_thread, http.client.HTTPSConnection.connect
    cancel, close = threading.Timer.cancel, http.client.HTTPSConnection.close
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:

        def interrupt(at_step):
            in_main = threading.current_thread() is threading.main_thread()
            if at_step == step and in_main and any(r.method == "POST" for r in sim.requests):
                signal.raise_signal(signum)

        def started(thread):
            threads.append(thread)
            start(thread)

        def connected(connection):
            connections.append(connection)
            connect(connection)

        def cancelled(timer):
            interrupt("cancel")
            cancel(timer)

        def closing(connection):
            interrupt("close")
            close(connection)
            closed.append(connection)

        monkeypatch.setattr(escl_protocol, "start_helper_thread", started)
        monkeypatch.setattr(threading.Timer, "cancel", cancelled)
        monkeypatch.setattr(http.client.HTTPSConnection, "connect", connected)
        monkeypatch.setattr(http.client.HTTPSConnection, "close", closing)
        code, report, _ = pull(sim, roots)
    assert_stopped(roots, signum, code, report)
    timers = [thread for thread in threads if isinstance(thread, threading.Timer)]
    assert timers and all(timer.finished.is_set() for timer in timers)
    assert connections and all(connection in closed for connection in connections)
