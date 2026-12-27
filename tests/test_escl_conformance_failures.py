"""Deterministic eSCL protocol, transport, option, and security failure conformance (#191)."""

from __future__ import annotations

import socket
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from iceshelf_capture import limits
from iceshelf_capture.escl_protocol import JOB_MAY_REMAIN, Client, ProtocolError
from iceshelf_capture.escl_pull import escl_pull, escl_pull_report, report_exit_code
from tests import escl_sim
from tests.escl_queue_helpers import Layout, submit, write_config
from tests.escl_sim import EsclSimulator, Scenario, StatusResponse, TimelineStep, e1_one_sheet
from tests.escl_sim_scenarios import (
    create_rejected,
    duplicate_job_info_status,
    mid_job_cert_swap,
    oversized_scanner_status,
    panel_cancel_with_partial_document,
    partial_transfer,
    standby_down_device,
    standby_wake_then_ready,
    unsupported_jpeg_document,
)


@pytest.fixture
def roots(tmp_path: Path) -> tuple[Path, Path]:
    spool, state = tmp_path / "spool", tmp_path / "state"
    spool.mkdir()
    state.mkdir(mode=0o700)
    return spool, state


def pull(sim: EsclSimulator, roots: tuple[Path, Path], **kwargs):
    return escl_pull(
        sim.url,
        *roots,
        pin=sim.tls.fingerprint_sha256,
        mode=limits.DEFAULT_MODE,
        poll_interval=0.005,
        **kwargs,
    )


def _unused_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"resolution": 150},
        {"color": "cmyk"},
        {"pin": "not-a-hex-pin"},
    ],
)
def test_unsupported_local_options_fail_before_contact(
    roots: tuple[Path, Path], tls_material, kwargs: dict
) -> None:
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        params = {"pin": sim.tls.fingerprint_sha256, "mode": limits.DEFAULT_MODE, **kwargs}
        report = escl_pull_report(sim.url, *roots, **params)
        assert report.outcome == "failed"
        assert report.reason == "configuration_error"
        assert report_exit_code(report) == 4
        assert report.receipt is None
        assert not sim.requests
    assert not list(roots[0].iterdir())


def test_plain_http_url_rejected_before_contact(roots: tuple[Path, Path], tls_material) -> None:
    report = escl_pull_report(
        "http://127.0.0.1:443/eSCL/",
        *roots,
        pin=tls_material.fingerprint_sha256,
        mode=limits.DEFAULT_MODE,
    )
    assert report.outcome == "failed"
    assert report.reason == "configuration_error"
    assert report_exit_code(report) == 4
    assert not list(roots[0].iterdir())


@pytest.mark.parametrize("status", [400, 409, 415, 501])
def test_device_rejects_unsupported_settings_on_create(
    roots: tuple[Path, Path], tls_material, status: int
) -> None:
    with EsclSimulator(create_rejected(status), tls_material) as sim:
        report = pull(sim, roots)
        assert report.outcome == "failed"
        assert report.reason == "transport_error"
        assert report.error == f"ScanJobs returned HTTP {status}."
        assert report_exit_code(report) == 4
        assert report.receipt is None
        assert [r.method for r in sim.requests] == ["GET", "POST"]
    assert not list(roots[0].iterdir())
    assert not list((roots[1] / "quarantine").iterdir())


def test_unsupported_jpeg_format_served_on_next_document_is_quarantined(
    roots: tuple[Path, Path], tls_material
) -> None:
    scenario = unsupported_jpeg_document()
    jpeg_bytes = scenario.next_documents[0].data
    with EsclSimulator(scenario, tls_material) as sim:
        report = pull(sim, roots)
        assert report.outcome == "quarantined"
        assert report.reason == "inspect_failed"
        assert report.error == "INPUT_REJECTED"
        assert report_exit_code(report) == 2
        assert report.receipt is None
        assert len(report.quarantine_receipts) == 1
        assert sim.requests[-1].method == "DELETE"
    assert not list(roots[0].iterdir())
    quarantined = roots[1] / report.quarantine_receipts[0].location
    assert quarantined.read_bytes() == jpeg_bytes


@pytest.mark.parametrize("pwg_state", ["Down", "Stopped", "Testing"])
def test_standby_or_stopped_device_refused_without_job(
    roots: tuple[Path, Path], tls_material, pwg_state: str
) -> None:
    with EsclSimulator(standby_down_device(pwg_state), tls_material) as sim:
        report = pull(sim, roots)
        assert report.outcome == "refused"
        assert report.reason == "precheck"
        assert report_exit_code(report) == 3
        assert report.receipt is None
        assert [r.method for r in sim.requests] == ["GET"]
    assert not list(roots[0].iterdir())


@pytest.mark.parametrize("exhaust", [False, True])
def test_standby_503_on_status_bounded_and_recovers(
    roots: tuple[Path, Path], tls_material, exhaust: bool
) -> None:
    scenario = standby_wake_then_ready(retries=2, retry_after=0)
    with EsclSimulator(scenario, tls_material) as sim:
        report = pull(sim, roots, max_attempts=2 if exhaust else 3)
        if exhaust:
            assert report.outcome == "failed"
            assert report.reason == "transport_error"
            assert report.error == "503 retry attempts exhausted."
            assert not any(r.method == "POST" for r in sim.requests)
        else:
            assert report.outcome == "promoted", report
            assert sim.requests[-1].method == "DELETE"
    assert len(list(roots[0].iterdir())) == (0 if exhaust else 1)


def test_busy_503_on_create_exhausted_leaves_no_job(roots: tuple[Path, Path], tls_material) -> None:
    scenario = create_rejected(503)
    scenario.create_job_headers = {"Retry-After": "0"}
    with EsclSimulator(scenario, tls_material) as sim:
        report = pull(sim, roots, max_attempts=2)
        assert report.outcome == "failed"
        assert report.reason == "transport_error"
        assert report.error == "503 retry attempts exhausted."
        assert [r.method for r in sim.requests] == ["GET", "POST", "POST"]
    assert not list(roots[0].iterdir())


def test_unreachable_device_fails_cleanly_in_pull_and_queue(
    roots: tuple[Path, Path], tls_material, tmp_path: Path
) -> None:
    port = _unused_loopback_port()
    dead_url = f"https://127.0.0.1:{port}"
    report = escl_pull(
        dead_url,
        *roots,
        pin=tls_material.fingerprint_sha256,
        timeout=2,
        mode=limits.DEFAULT_MODE,
    )
    assert report.outcome == "failed"
    assert report.reason == "transport_error"
    assert report_exit_code(report) == 4
    assert report.receipt is None
    assert not list(roots[0].iterdir())
    assert not list((roots[1] / "quarantine").iterdir())

    queue_root = tmp_path / "queue"
    queue_root.mkdir()
    lay = Layout(queue_root)
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        write_config(lay.config, sim)
    cfg = lay.config.read_text().replace(sim.url, dead_url)
    lay.config.write_text(cfg)
    request_id = submit(lay.requests)
    lay.run()
    result = lay.result(request_id)
    assert result["outcome"] == "failed"
    assert result["exit_code"] == 4
    assert result["report"]["reason"] == "transport_error"
    assert not lay.batches()
    assert lay.done() == [f"{request_id}.json"]


def test_panel_cancel_with_delivered_partial_pdf_is_quarantined_never_promoted(
    roots: tuple[Path, Path], tls_material
) -> None:
    scenario = panel_cancel_with_partial_document(pages=2)
    with EsclSimulator(scenario, tls_material) as sim:
        report = pull(sim, roots)
        assert report.outcome == "quarantined"
        assert report.reason == "job_not_completed"
        assert report.job_state == "Canceled"
        assert report_exit_code(report) == 2
        assert report.receipt is None
        assert len(report.quarantine_receipts) == 1
        assert report.quarantine_receipts[0].reason == "job_not_completed"
        assert sim.requests[-1].method == "DELETE"
    assert not list(roots[0].iterdir())


@pytest.mark.parametrize("mode", ["content_length", "chunked", "close_delimited"])
def test_partial_transfer_never_published_as_success(
    roots: tuple[Path, Path], tls_material, mode: str
) -> None:
    with EsclSimulator(partial_transfer(mode), tls_material) as sim:
        report = pull(sim, roots)
        assert report.receipt is None
        assert sim.requests[-1].method == "DELETE"
        if mode == "content_length":
            assert report.outcome == "failed"
            assert report.reason == "transport_error"
            assert report.error == "Truncated NextDocument response."
            assert not report.quarantine_receipts
        elif mode == "chunked":
            assert report.outcome == "failed"
            assert report.reason == "transport_error"
            assert not report.quarantine_receipts
        else:
            assert report.outcome == "quarantined"
            assert report.reason == "inspect_failed"
            assert report.error == "INPUT_REJECTED"
            assert len(report.quarantine_receipts) == 1
    assert not list(roots[0].iterdir())
    assert not list((roots[1] / "downloads").iterdir())


def test_duplicate_job_info_in_status_fails_and_deletes(
    roots: tuple[Path, Path], tls_material
) -> None:
    with EsclSimulator(duplicate_job_info_status(), tls_material) as sim:
        report = pull(sim, roots)
        assert report.outcome == "failed"
        assert report.reason == "transport_error"
        assert report.error == "Duplicate JobInfo for this job."
        assert report.receipt is None
        assert any(r.method == "DELETE" for r in sim.requests)
    assert not list(roots[0].iterdir())


def test_oversized_scanner_status_at_precheck_fails_without_job(
    roots: tuple[Path, Path], tls_material
) -> None:
    with EsclSimulator(oversized_scanner_status(), tls_material) as sim:
        report = pull(sim, roots)
        assert report.outcome == "failed"
        assert report.reason == "transport_error"
        assert report.error == "ScannerStatus XML exceeds size limit."
        assert [r.method for r in sim.requests] == ["GET"]
    assert not list(roots[0].iterdir())


@pytest.mark.parametrize(
    ("omit_location", "location", "expected_error"),
    [
        (True, None, "ScanJobs omitted Location."),
        (False, "https://evil.invalid/eSCL/ScanJobs/job1", "Unsafe job Location or JobUri."),
        (False, "/eSCL/ScanJobs/../secret", "Unsafe job Location or JobUri."),
    ],
)
def test_bad_create_location_header_fails_without_following(
    roots: tuple[Path, Path],
    tls_material,
    omit_location: bool,
    location: str | None,
    expected_error: str,
) -> None:
    scenario = Scenario(
        create_job_status=201,
        omit_create_location=omit_location,
        create_job_location=location,
        timeline=[TimelineStep("Completed", 1, "ScannerAdfEmpty", pwg_state="Idle")],
        next_documents=[StatusResponse(status=404)],
    )
    with EsclSimulator(scenario, tls_material) as sim:
        report = pull(sim, roots)
        assert report.outcome == "failed"
        assert report.reason == "transport_error"
        # The device answered 201: it may hold a job, and no safe URL exists to delete it (#67).
        assert report.error == f"{expected_error} {JOB_MAY_REMAIN}"
        assert report.receipt is None
        assert [r.method for r in sim.requests] == ["GET", "POST"]
    assert not list(roots[0].iterdir())


def test_mid_job_certificate_swap_fails_pin_check_before_http_bytes(
    roots: tuple[Path, Path], tls_material, other_tls_material
) -> None:
    with EsclSimulator(mid_job_cert_swap(other_tls_material), tls_material) as sim:
        report = pull(sim, roots)
        assert report.outcome == "failed"
        assert report.reason == "transport_error"
        assert report.error == "Device certificate pin mismatch."
        assert report.receipt is None
        # Only precheck GET and job POST happened under the original cert; no HTTP bytes were
        # sent on the swapped certificate.
        assert [r.method for r in sim.requests] == ["GET", "POST"]
    assert not list(roots[0].iterdir())
    assert not list((roots[1] / "downloads").iterdir())


def test_a_create_timeout_says_that_the_job_may_remain(
    roots: tuple[Path, Path], tls_material, monkeypatch
) -> None:
    accept = escl_sim.EsclRequestHandler.do_POST

    def late_answer(handler) -> None:
        time.sleep(1)
        accept(handler)

    monkeypatch.setattr(escl_sim.EsclRequestHandler, "do_POST", late_answer)
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        report = pull(sim, roots, timeout=0.4)
        assert report.outcome == "failed"
        assert report.reason == "transport_error"
        assert report.error is not None and report.error.endswith(JOB_MAY_REMAIN)
        assert "DELETE" not in [r.method for r in sim.requests]
    assert not list(roots[0].iterdir())


def test_a_deadline_that_ends_with_the_create_answer_still_deletes_the_job(
    roots: tuple[Path, Path], tls_material, monkeypatch
) -> None:
    validate = Client.job_path

    def validate_slowly(client, location: str) -> str:
        job = validate(client, location)
        monkeypatch.setattr(Client, "job_path", validate)
        time.sleep(0.6)  # the deadline of the POST ends while its answer is being read
        return job

    monkeypatch.setattr(Client, "job_path", validate_slowly)
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        report = pull(sim, roots, timeout=0.5)
        assert "DELETE" in [r.method for r in sim.requests]
        assert JOB_MAY_REMAIN not in (report.error or "")


def test_a_stop_signal_after_the_create_answer_deletes_the_job_and_ends_the_run(
    roots: tuple[Path, Path], tls_material, monkeypatch
) -> None:
    request = Client.request

    @contextmanager
    def interrupted(client, method, *args, **kwargs):
        with request(client, method, *args, **kwargs) as response:
            yield response
            if method == "POST":  # the handler of escl-pull raises while the answer is closed
                raise ProtocolError("Job interrupted by SIGTERM.")

    monkeypatch.setattr(Client, "request", interrupted)
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        report = pull(sim, roots)
        calls = [(r.method, r.path.rsplit("/", 1)[-1]) for r in sim.requests]
    assert report.outcome == "failed"
    assert "SIGTERM" in (report.error or "") and JOB_MAY_REMAIN not in report.error
    assert "DELETE" in [method for method, _ in calls]
    assert "NextDocument" not in [last for _, last in calls]
    assert list(roots[0].iterdir()) == []


def test_a_refused_create_leaves_no_job_to_mention(roots: tuple[Path, Path], tls_material) -> None:
    with EsclSimulator(create_rejected(409), tls_material) as sim:
        report = pull(sim, roots)
        assert report.error == "ScanJobs returned HTTP 409."
