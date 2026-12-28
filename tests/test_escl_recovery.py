"""Stop signals during NextDocument, real SIGKILL at fetch, and unchanged Handover faults."""

import json
import os
import signal
import subprocess
import sys
import time
from contextlib import contextmanager

import pytest

from iceshelf_capture.escl_pull import layout
from tests.escl_sim import EsclSimulator, blocking_next_document, e1_one_sheet
from tests.thread_signals import STOP_BITS, STOP_SIGNALS, still_running, tgkill, thread_status

# Bound on the shutdown after the stop signal. The device answers NextDocument only after
# 60 s and --document-timeout is 300 s by default, so an exit inside it waited for neither.
SHUTDOWN = 20


def pull_args(sim, tls_material, spool, state, *extra):
    return [
        sys.executable,
        "-c",
        "from iceshelf_capture.cli import app; app()",
        "escl-pull",
        sim.url,
        str(spool),
        "--state",
        str(state),
        "--pin",
        tls_material.fingerprint_sha256,
        "--isolation",
        "limits-only",
        "--poll-interval",
        "0.005",
        "--timeout",
        # Bounds the job DELETE after the stop and the status poller's last request: long
        # enough for a TLS handshake under load, short enough to stay well inside SHUTDOWN.
        "2",
        *extra,
    ]


@contextmanager
def blocked_pull(sim, args):
    """A running escl-pull whose NextDocument request the simulator holds for 60 s."""
    process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        deadline = time.monotonic() + 30
        while not any(r.path.endswith("/NextDocument") for r in sim.requests):
            assert process.poll() is None
            assert time.monotonic() < deadline, "NextDocument never arrived"
            time.sleep(0.01)
        yield process
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()


def assert_stopped(process, sim, signum):
    """The stop contract: failed, transport_error, the signal named, exit 4, job deleted."""
    stdout, stderr = process.communicate(timeout=SHUTDOWN)
    assert process.returncode == 4, (stdout, stderr)
    report = json.loads(stdout)
    assert report["outcome"] == "failed"
    assert report["reason"] == "transport_error"
    assert signal.Signals(signum).name in report["error"]
    job = next(
        r.path.removesuffix("/NextDocument")
        for r in sim.requests
        if r.path.endswith("/NextDocument")
    )
    assert any(r.method == "DELETE" and r.path == job for r in sim.requests)


def assert_next_run_recovers(tls_material, spool, state):
    assert not list(spool.iterdir())
    assert not list((state / "downloads").iterdir())
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        args = pull_args(sim, tls_material, spool, state)
        result = subprocess.run(args, capture_output=True, timeout=30)
        assert result.returncode == 0, (result.stdout, result.stderr)
        report = json.loads(result.stdout)
        assert report["outcome"] == "promoted"
        assert report["recovered"] == []
    assert len(list(spool.glob("scan-*"))) == 1
    assert not list((state / "downloads").iterdir())


def directories(tmp_path):
    spool, state = tmp_path / "spool", tmp_path / "state"
    spool.mkdir()
    state.mkdir(mode=0o700)
    return spool, state


@pytest.mark.parametrize("signum", STOP_SIGNALS)
def test_signal_deletes_blocked_job_and_next_run_recovers(tmp_path, tls_material, signum):
    spool, state = directories(tmp_path)
    with EsclSimulator(blocking_next_document(delay=60), tls_material) as sim:
        with blocked_pull(sim, pull_args(sim, tls_material, spool, state)) as process:
            # A stop signal sent to the process: the helper threads block it (#210), so the
            # kernel delivers it to the main thread, whose handler ends the NextDocument read
            # at once. The shutdown is then bounded by --timeout (the DELETE), not by the
            # device's answer or --document-timeout.
            process.send_signal(signum)
            assert_stopped(process, sim, signum)
    assert_next_run_recovers(tls_material, spool, state)


@pytest.mark.parametrize(
    "document_timeout", [(), ("--document-timeout", "600")], ids=["default", "600s"]
)
@pytest.mark.parametrize("signum", STOP_SIGNALS)
def test_a_stop_signal_at_a_helper_thread_cannot_delay_the_stop(
    tmp_path, tls_material, signum, document_timeout
):
    """#210: a helper thread never takes a stop signal, so the main thread handles it at once.

    A thread-directed signal stands in for the kernel picking a helper thread. Before the fix
    the helper took it, and the main thread ran the handler only when its NextDocument read
    returned: after the device's answer or --document-timeout. Now every helper thread blocks
    the stop signals, so such a signal stays pending on the helper, and the kernel can deliver
    a stop signal sent to the process to the main thread only.
    """
    spool, state = directories(tmp_path)
    with EsclSimulator(blocking_next_document(delay=60), tls_material) as sim:
        args = pull_args(sim, tls_material, spool, state, *document_timeout)
        with blocked_pull(sim, args) as process:
            pid = process.pid
            status = thread_status(pid)
            assert not int(status[pid]["SigBlk"], 16) & STOP_BITS
            # Every non-main thread, not only the ones known today: a thread started without
            # start_helper_thread fails here. Today these are at least the escl-status poller
            # and the deadline timer of the in-flight request.
            helpers = {tid: fields for tid, fields in status.items() if tid != pid}
            assert len(helpers) >= 2, status
            for fields in helpers.values():
                assert int(fields["SigBlk"], 16) & STOP_BITS == STOP_BITS, fields
            aimed = [tid for tid in helpers if tgkill(pid, tid, signum)]
            pending = {tid: f for tid, f in thread_status(pid).items() if tid in aimed}
            holding = {
                tid for tid, f in pending.items() if int(f["SigPnd"], 16) & (1 << (signum - 1))
            }
            # The two long-lived helpers outlive the NextDocument read; neither took it.
            assert len(holding) >= 2, pending
            # A deadline timer of a status poll can end just now: the kernel drops its pending
            # signals before the thread leaves /proc. Any other helper would have taken it.
            assert not still_running(pid, set(pending) - holding), pending
            assert process.poll() is None
            process.send_signal(signum)
            assert_stopped(process, sim, signum)
    assert_next_run_recovers(tls_material, spool, state)


@pytest.mark.parametrize(
    "fault",
    [
        "escl-after-fetch",
        "promote-after-receipt",
        "promote-after-move",
        "promote-after-manifest",
        "promote-after-publish",
    ],
)
def test_sigkill_recovery_no_loss_duplicate_or_partial(tmp_path, tls_material, fault):
    spool, state = tmp_path / "spool", tmp_path / "state"
    spool.mkdir()
    state.mkdir(mode=0o700)
    scenario = e1_one_sheet()
    original = scenario.next_documents[0].data
    code = (
        "from iceshelf_capture import resume; resume._ALLOW_FAULT_POINTS=True; "
        "from iceshelf_capture.cli import app; app()"
    )
    with EsclSimulator(scenario, tls_material) as sim:
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                code,
                "escl-pull",
                sim.url,
                str(spool),
                "--state",
                str(state),
                "--pin",
                tls_material.fingerprint_sha256,
                "--isolation",
                "limits-only",
                "--poll-interval",
                "0.005",
            ],
            env=dict(os.environ, ICESHELF_CAPTURE_FAULT_POINT=fault),
            capture_output=True,
            timeout=15,
        )
        assert result.returncode == -signal.SIGKILL, (result.stdout, result.stderr)
    with layout(spool, state):
        pass
    paths = list((state / "quarantine").iterdir()) + list(spool.glob("scan-*/*.pdf"))
    assert len(paths) == 1
    assert paths[0].read_bytes() == original
    assert not list((state / "downloads").iterdir())
    assert not list(spool.glob(".spcap-promote-*"))
    for batch in spool.iterdir():
        assert (batch / "intake.json").is_file()
        assert len(list(batch.glob("*.pdf"))) == 1
    before = {
        str(p.relative_to(tmp_path)): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()
    }
    with layout(spool, state) as (_, _, recovered):
        assert not recovered
    after = {
        str(p.relative_to(tmp_path)): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()
    }
    assert before == after
