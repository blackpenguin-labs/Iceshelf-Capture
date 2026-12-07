"""Operator diagnostics of the eSCL pull path: no layout leak, honest reasons, errno kept (#94)."""

import errno

import pytest

from iceshelf_capture import worker_runner
from iceshelf_capture.errors import CaptureError, IsolationError
from iceshelf_capture.escl_protocol import Client, ProtocolError
from iceshelf_capture.escl_pull import escl_pull, escl_pull_report
from tests.escl_sim import EsclSimulator, e1_one_sheet

PIN = "a" * 64


def test_configuration_error_has_no_host_paths(tmp_path):
    spool = tmp_path / "secret-tenant" / "spool"
    state = tmp_path / "secret-tenant" / "state"
    report = escl_pull_report("https://h/eSCL", spool, state, pin=PIN)
    assert report.outcome == "failed" and report.reason == "configuration_error"
    assert report.error == "ENOENT"
    dumped = report.model_dump_json()
    assert "secret-tenant" not in dumped and str(tmp_path) not in dumped


@pytest.fixture
def roots(tmp_path):
    spool, state = tmp_path / "spool", tmp_path / "state"
    spool.mkdir()
    state.mkdir(mode=0o700)
    return spool, state


def run(sim, roots):
    return escl_pull(
        sim.url,
        *roots,
        pin=sim.tls.fingerprint_sha256,
        mode="limits-only",
        poll_interval=0.005,
    )


def fail_inspect(monkeypatch, code):
    def fail(*args, **kwargs):
        raise IsolationError(code)

    monkeypatch.setattr(worker_runner, "inventory_snapshot_result", fail)


def test_isolation_unavailable_is_failed_and_visible(roots, tls_material, monkeypatch):
    fail_inspect(monkeypatch, "ISOLATION_UNAVAILABLE")
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        report = run(sim, roots)
        assert sim.requests[-1].method == "DELETE"
    assert report.outcome == "failed"
    assert report.reason == "inspect_unavailable"
    assert report.error == "ISOLATION_UNAVAILABLE"
    assert not report.receipt and not report.quarantine_receipts
    assert not list(roots[0].iterdir())
    # The scan is kept, not discarded: the next run quarantines it as interrupted.
    assert len(list((roots[1] / "downloads").iterdir())) == 1


@pytest.mark.parametrize(
    "code", ["INPUT_REJECTED", "WORKER_TIMEOUT", "RESOURCE_LIMIT", "WORKER_PROTOCOL"]
)
def test_other_isolation_errors_stay_per_file_quarantine_with_code(
    roots, tls_material, monkeypatch, code
):
    # The per-file policy for timeout/resource limit is pending owner decision #97.
    fail_inspect(monkeypatch, code)
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        report = run(sim, roots)
    assert report.outcome == "quarantined" and report.reason == "inspect_failed"
    assert report.error == code
    assert report.quarantine_receipts[0].reason == "inspect_failed"
    assert not list((roots[1] / "downloads").iterdir())


def test_plain_capture_error_in_inspect_has_fixed_error(roots, tls_material, monkeypatch):
    def fail(*args, **kwargs):
        raise CaptureError("/var/lib/secret-tenant/x is bad")

    monkeypatch.setattr(worker_runner, "inventory_snapshot_result", fail)
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        report = run(sim, roots)
    assert report.reason == "inspect_failed" and report.error == "CaptureError"
    assert "secret-tenant" not in report.model_dump_json()


def test_caller_oserror_in_with_body_propagates(tls_material):
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        client = Client(sim.url, tls_material.fingerprint_sha256)
        with pytest.raises(OSError) as caught:
            with client.request("GET", "/eSCL/ScannerStatus"):
                raise OSError(errno.ENOSPC, "No space left on device")
        assert caught.value.errno == errno.ENOSPC


def test_body_read_failure_is_still_a_transport_error(tls_material, monkeypatch):
    def broken(self, amt=None):
        raise TimeoutError("timed out")

    monkeypatch.setattr("http.client.HTTPResponse.read", broken)
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        client = Client(sim.url, tls_material.fingerprint_sha256)
        with pytest.raises(ProtocolError, match="TimeoutError"):
            client.status()
