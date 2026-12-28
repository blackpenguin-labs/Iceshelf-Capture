"""A stop signal at any point of escl-pull ends the job accounted for (#84).

The handler only records the signal. It interrupts blocking calls; everywhere else the pull
notices it at defined points, so no signal can fall between the create answer and the DELETE.
"""

import errno
import os
import signal
import threading
import time
from contextlib import contextmanager

import pytest

from iceshelf_capture import cli_escl, escl_protocol, worker_runner
from iceshelf_capture import escl_pull as pull_module
from iceshelf_capture.errors import IsolationError
from iceshelf_capture.escl_protocol import JOB_MAY_REMAIN, Client, ProtocolError
from tests.escl_sim import EsclSimulator, e1_one_sheet, e3_panel_cancel
from tests.escl_stop_pull import assert_stopped, pull
from tests.thread_signals import STOP_SIGNALS

pytestmark = pytest.mark.parametrize("signum", STOP_SIGNALS)


@pytest.fixture
def roots(tmp_path):
    spool, state = tmp_path / "spool", tmp_path / "state"
    spool.mkdir()
    state.mkdir(mode=0o700)
    return spool, state


@pytest.fixture
def at(monkeypatch, signum):
    """Raise the stop signal in the main thread when ``owner.name`` is called, before or after."""

    def patch(owner, name, *, after=False):
        real = getattr(owner, name)

        def signalled(*args, **kwargs):
            if not after:
                signal.raise_signal(signum)
            result = real(*args, **kwargs)
            if after:
                signal.raise_signal(signum)
            return result

        monkeypatch.setattr(owner, name, signalled)

    return patch


def quarantined(report):
    return [receipt["reason"] for receipt in report["quarantine_receipts"]]


def test_before_the_create_request(roots, tls_material, at, signum):
    at(Client, "create")
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        code, report, methods = pull(sim, roots)
    assert_stopped(roots, signum, code, report)
    assert methods == ["GET"]
    assert JOB_MAY_REMAIN not in report["error"]


def test_while_the_create_answer_is_read(roots, tls_material, at, signum):
    at(Client, "job_path")
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        code, report, methods = pull(sim, roots)
    assert_stopped(roots, signum, code, report)
    assert "DELETE" in methods or report["error"].endswith(JOB_MAY_REMAIN)


@pytest.mark.parametrize("after", [False, True])
def test_between_the_create_answer_and_the_download(roots, tls_material, at, signum, after):
    if after:
        at(Client, "create", after=True)
    else:
        at(pull_module, "Evidence")
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        code, report, methods = pull(sim, roots)
    assert_stopped(roots, signum, code, report)
    assert methods.count("DELETE") == 1
    assert JOB_MAY_REMAIN not in report["error"]


def test_after_a_document_was_stored(roots, tls_material, at, signum):
    at(pull_module, "fault_point")
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        code, report, methods = pull(sim, roots)
    assert_stopped(roots, signum, code, report)
    assert methods.count("DELETE") == 1
    assert quarantined(report) == ["transport_error"]


def test_before_a_deadline_timer_starts(roots, tls_material, at, signum):
    at(escl_protocol, "start_helper_thread")
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        code, report, methods = pull(sim, roots)
    assert_stopped(roots, signum, code, report)
    assert methods == []


def test_before_the_deadline_timer_of_the_download_starts(roots, tls_material, signum, monkeypatch):
    real = escl_protocol.start_helper_thread
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:

        def signalled(thread):
            created = any(request.method == "POST" for request in sim.requests)
            if created and threading.current_thread() is threading.main_thread():
                signal.raise_signal(signum)
            real(thread)

        monkeypatch.setattr(escl_protocol, "start_helper_thread", signalled)
        code, report, methods = pull(sim, roots)
    assert_stopped(roots, signum, code, report)
    assert methods.count("DELETE") == 1


@pytest.mark.parametrize("scenario", [e1_one_sheet, e3_panel_cancel])
def test_during_the_delete(roots, tls_material, at, signum, scenario):
    replay = scenario()
    replay.initial_adf_state = "ScannerAdfLoaded"
    at(Client, "delete")
    with EsclSimulator(replay, tls_material) as sim:
        code, report, methods = pull(sim, roots)
    assert_stopped(roots, signum, code, report)
    assert methods.count("DELETE") == 1


def test_a_second_signal_does_not_interrupt_the_delete(roots, tls_material, at, signum):
    at(pull_module, "Evidence")
    at(Client, "delete")
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        code, report, methods = pull(sim, roots)
    assert_stopped(roots, signum, code, report)
    assert methods.count("DELETE") == 1


def test_a_failed_delete_does_not_hide_the_signal(roots, tls_material, at, signum, monkeypatch):
    def refused(client, job):
        raise ProtocolError("DELETE returned HTTP 500.")

    monkeypatch.setattr(Client, "delete", refused)
    at(pull_module, "Evidence")
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        code, report, _ = pull(sim, roots)
    assert_stopped(roots, signum, code, report)
    assert report["error"].endswith(f"DELETE returned HTTP 500. {JOB_MAY_REMAIN}")


def test_a_failed_listing_does_not_hide_the_signal(roots, tls_material, signum, monkeypatch):
    real = pull_module.list_directory
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:

        def failing(fd):
            if any(r.method == "DELETE" for r in sim.requests):
                signal.raise_signal(signum)
                raise OSError(errno.EIO, "synthetic")
            return real(fd)

        monkeypatch.setattr(pull_module, "list_directory", failing)
        code, report, methods = pull(sim, roots)
    assert_stopped(roots, signum, code, report)
    assert report["error"].endswith("EIO")
    assert methods.count("DELETE") == 1


def test_a_failed_delete_is_reported_when_the_listing_fails_too(
    roots, tls_material, signum, monkeypatch
):
    real, refused = pull_module.list_directory, []

    def refuse(client, job):
        refused.append(job)
        raise ProtocolError("DELETE returned HTTP 500.")

    def failing(fd):
        if refused:
            signal.raise_signal(signum)
            raise OSError(errno.EIO, "synthetic")
        return real(fd)

    monkeypatch.setattr(Client, "delete", refuse)
    monkeypatch.setattr(pull_module, "list_directory", failing)
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        code, report, _ = pull(sim, roots)
    assert_stopped(roots, signum, code, report)
    assert report["error"].endswith(f"EIO {JOB_MAY_REMAIN}")


def test_during_the_inspection(roots, tls_material, at, signum):
    at(worker_runner, "inventory_snapshot_result")
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        code, report, methods = pull(sim, roots)
    assert_stopped(roots, signum, code, report)
    assert methods.count("DELETE") == 1
    assert quarantined(report) == ["transport_error"]


def test_a_running_inspection_ends_at_once(roots, tls_material, at, signum, monkeypatch):
    at(worker_runner, "_exchange")
    monkeypatch.setattr(worker_runner, "_classify", lambda *_: pytest.fail("not stopped"))
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        code, report, _ = pull(sim, roots)
    assert_stopped(roots, signum, code, report)
    assert quarantined(report) == ["transport_error"]


def test_the_worker_cleanup_is_not_interrupted(roots, tls_material, signum, monkeypatch):
    real, killed = os.killpg, []

    def signalled(group, number):
        signal.raise_signal(signum)
        killed.append(number)
        real(group, number)

    monkeypatch.setattr(worker_runner.os, "killpg", signalled)
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        code, report, _ = pull(sim, roots)
    assert_stopped(roots, signum, code, report)
    assert killed == [signal.SIGKILL]


@pytest.mark.parametrize("delete_fails", [False, True])
def test_during_the_quarantine(roots, tls_material, at, signum, monkeypatch, delete_fails):
    def ended(*args, **kwargs):
        raise IsolationError("WORKER_CRASH", "synthetic")

    def refused(client, job):
        raise ProtocolError("DELETE returned HTTP 500.")

    monkeypatch.setattr(worker_runner, "inventory_snapshot_result", ended)
    if delete_fails:
        monkeypatch.setattr(Client, "delete", refused)
    at(pull_module.Handover, "quarantine_file")
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        code, report, _ = pull(sim, roots)
    assert_stopped(roots, signum, code, report)
    if delete_fails:
        assert report["error"].endswith(f"DELETE returned HTTP 500. {JOB_MAY_REMAIN}")
    else:
        assert report["error"].endswith(" WORKER_CRASH")
        assert quarantined(report) == ["inspect_failed"]


@pytest.mark.parametrize("code", ["WORKER_CRASH", "ISOLATION_UNAVAILABLE"])
def test_a_failed_inspection_does_not_hide_the_signal(
    roots, tls_material, signum, monkeypatch, code
):
    """Ctrl-C reaches the worker too, and its failure can be on its way before the handler runs."""

    class Failed(IsolationError):
        @property
        def code(self):
            signal.raise_signal(signum)
            return code

        @code.setter
        def code(self, value):
            pass

    def ended(*args, **kwargs):
        raise Failed(code, "synthetic")

    monkeypatch.setattr(worker_runner, "inventory_snapshot_result", ended)
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        exit_code, report, _ = pull(sim, roots)
    if code == "WORKER_CRASH":
        assert_stopped(roots, signum, exit_code, report)
        assert quarantined(report) == ["transport_error"]
    else:
        assert (exit_code, report["reason"]) == (4, "inspect_unavailable")
        name = signal.Signals(signum).name
        assert report["error"] == f"Job interrupted by {name}. ISOLATION_UNAVAILABLE"
        assert not list(roots[0].iterdir())


@pytest.mark.parametrize(
    "step", [(pull_module, "sha256"), (pull_module.Handover, "promote")], ids=lambda step: step[1]
)
def test_right_before_the_hand_over(roots, tls_material, at, signum, step):
    at(*step)
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        code, report, _ = pull(sim, roots)
    assert_stopped(roots, signum, code, report)
    assert quarantined(report) == ["transport_error"]


def test_a_conflict_before_the_hand_over_does_not_hide_the_signal(
    roots, tls_material, at, signum, monkeypatch
):
    monkeypatch.setattr(pull_module, "new_id", lambda: "pr-20270101T000000Z-0123456789abcdef")
    (roots[0] / "scan-pr-20270101T000000Z-0123456789abcdef").mkdir()
    at(pull_module.Handover, "quarantine_file")
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        code, report, _ = pull(sim, roots)
    (roots[0] / "scan-pr-20270101T000000Z-0123456789abcdef").rmdir()
    assert_stopped(roots, signum, code, report)
    assert quarantined(report) == ["handover_failed"]


@pytest.mark.parametrize("end", ["no_document", "inspect_failed", "delete_failed"])
def test_while_the_report_is_built(roots, tls_material, at, signum, monkeypatch, end):
    """The outcome is computed; the signal still arrived before the run was over."""
    replay = e1_one_sheet()
    if end == "no_document":
        replay = e3_panel_cancel()
        replay.initial_adf_state = "ScannerAdfLoaded"
    elif end == "inspect_failed":

        def ended(*args, **kwargs):
            raise IsolationError("WORKER_CRASH", "synthetic")

        monkeypatch.setattr(worker_runner, "inventory_snapshot_result", ended)
    else:

        def refused(client, job):
            raise ProtocolError("DELETE returned HTTP 500.")

        monkeypatch.setattr(Client, "delete", refused)
    at(pull_module, "EsclReport")
    with EsclSimulator(replay, tls_material) as sim:
        code, report, _ = pull(sim, roots)
    assert_stopped(roots, signum, code, report)
    assert (JOB_MAY_REMAIN in report["error"]) == (end == "delete_failed")


def test_after_the_result_is_fixed(roots, tls_material, at, signum):
    """The report is complete on stdout; the signal then ends the process as usual."""
    at(cli_escl, "stopped", after=True)
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        code, report, _ = pull(sim, roots)
    assert (code, report["outcome"]) == ({15: 143, 2: 130}[signum], "promoted")


def test_a_failed_delete_is_reported_without_a_signal(roots, tls_material, signum, monkeypatch):
    def refused(client, job):
        raise ProtocolError("DELETE returned HTTP 500.")

    monkeypatch.setattr(Client, "delete", refused)
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        code, report, _ = pull(sim, roots)
    assert (code, report["error"]) == (4, f"DELETE returned HTTP 500. {JOB_MAY_REMAIN}")


def test_the_delete_does_not_wait_for_a_stalled_status_request(
    roots, tls_material, signum, monkeypatch
):
    status, download = Client.status, pull_module.download
    polling, deleted, waited = threading.Event(), threading.Event(), []

    def stalled(client, *args):
        if threading.current_thread() is not threading.main_thread():
            polling.set()
            waited.append(deleted.wait(5))
        return status(client, *args)

    def stopped(*args, **kwargs):
        assert polling.wait(5)
        signal.raise_signal(signum)
        return download(*args, **kwargs)

    delete = Client.delete

    def deleting(client, job):
        delete(client, job)
        deleted.set()

    monkeypatch.setattr(Client, "status", stalled)
    monkeypatch.setattr(Client, "delete", deleting)
    monkeypatch.setattr(pull_module, "download", stopped)
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        code, report, methods = pull(sim, roots)
    assert_stopped(roots, signum, code, report)
    assert methods.count("DELETE") == 1
    assert waited == [True]


def test_a_stop_while_the_poller_is_awaited_still_joins_it(
    roots, tls_material, signum, monkeypatch
):
    status, delete, finish = Client.status, Client.delete, pull_module.Evidence.finish
    finishing, deleted, ended = threading.Event(), threading.Event(), []

    def stalled(client, *args):
        if threading.current_thread() is threading.main_thread():
            return status(client, *args)
        assert finishing.wait(5)
        time.sleep(0.05)  # the main thread waits for this thread by now
        os.kill(os.getpid(), signum)
        assert deleted.wait(5)
        time.sleep(0.1)
        ended.append(True)
        return status(client, *args)

    def awaited(evidence, *args):
        finishing.set()
        return finish(evidence, *args)

    def deleting(client, job):
        delete(client, job)
        deleted.set()

    monkeypatch.setattr(Client, "status", stalled)
    monkeypatch.setattr(Client, "delete", deleting)
    monkeypatch.setattr(pull_module.Evidence, "finish", awaited)
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        code, report, methods = pull(sim, roots)
        joined = list(ended)
    assert_stopped(roots, signum, code, report)
    assert methods.count("DELETE") == 1
    assert joined == [True]


def test_a_stop_ends_the_wait_of_a_failed_job_for_the_poller(
    roots, tls_material, signum, monkeypatch
):
    status, delete = Client.status, Client.delete
    failing, deleted, waited = threading.Event(), threading.Event(), []

    def stalled(client, *args):
        if threading.current_thread() is not threading.main_thread():
            assert failing.wait(5)
            time.sleep(0.05)  # the main thread waits for this thread by now
            os.kill(os.getpid(), signum)
            waited.append(deleted.wait(5))
        return status(client, *args)

    def failed(*args):
        failing.set()
        raise ProtocolError("Truncated NextDocument response.")

    def deleting(client, job):
        delete(client, job)
        deleted.set()

    monkeypatch.setattr(Client, "status", stalled)
    monkeypatch.setattr(Client, "delete", deleting)
    monkeypatch.setattr(pull_module, "download", failed)
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        code, report, methods = pull(sim, roots)
    assert_stopped(roots, signum, code, report)
    assert methods.count("DELETE") == 1
    assert waited == [True]


def test_a_failed_delete_is_reported_when_the_state_cannot_be_closed(
    roots, tls_material, at, signum, monkeypatch
):
    real = pull_module.layout

    @contextmanager
    def failing(*args):
        with real(*args) as opened:
            yield opened
        raise OSError(errno.EIO, "synthetic")

    def refused(client, job):
        raise ProtocolError("DELETE returned HTTP 500.")

    monkeypatch.setattr(pull_module, "layout", failing)
    monkeypatch.setattr(Client, "delete", refused)
    at(pull_module, "Evidence")
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        code, report, _ = pull(sim, roots)
    assert_stopped(roots, signum, code, report)
    assert report["error"].endswith(f"EIO {JOB_MAY_REMAIN}")


def test_a_started_hand_over_is_finished_and_reported(roots, tls_material, at, signum):
    at(pull_module.Handover, "receipt")  # the durable record that starts the hand-over
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        code, report, _ = pull(sim, roots)
    assert (code, report["outcome"]) == (0, "promoted"), report
    assert len(list(roots[0].glob("scan-*/*.pdf"))) == 1
