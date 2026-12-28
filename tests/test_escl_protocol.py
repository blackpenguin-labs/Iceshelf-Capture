"""Strict XML, URL, retry, and post-create failure evidence."""

import signal
import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from iceshelf_capture.escl_protocol import (
    Client,
    ProtocolError,
    parse_status,
    scan_settings,
    start_helper_thread,
)
from iceshelf_capture.escl_pull import Evidence, escl_pull
from tests import escl_sim
from tests.escl_sim import EsclSimulator, TimelineStep, e1_one_sheet
from tests.escl_sim_xml import make_scanner_status_xml


@pytest.mark.parametrize(
    "payload",
    [
        b"<bad>",
        b"<!DOCTYPE foo><foo/>",
        b"<!ENTITY foo 'x'><foo/>",
        b"<foo/>",
        b"\xff",
        "<!DOCTYPE foo><foo/>".encode("utf-16"),
        make_scanner_status_xml("Idle", "ScannerAdfLoaded")
        .replace("<pwg:State>Idle</pwg:State>", "")
        .encode(),
        make_scanner_status_xml(
            "Idle", "ScannerAdfLoaded", ("/job", "Completed", -1, None)
        ).encode(),
    ],
)
def test_invalid_xml_rejected(payload):
    with pytest.raises(ProtocolError):
        parse_status(payload)


def test_namespaces_and_job_matching_contract():
    xml = make_scanner_status_xml(
        "Idle", "ScannerAdfEmpty", ("/eSCL/ScanJobs/id", "Completed", 3, None)
    )
    status = parse_status(xml.encode())
    assert status.jobs[0].images_completed == 3
    assert status.jobs[0].uri == "/eSCL/ScanJobs/id"
    assert b"RGB24" in scan_settings(True, 600, "rgb")
    assert b"BlackAndWhite1" in scan_settings(False, 100, "bw")


@pytest.mark.parametrize(
    "location",
    [
        "https://evil.invalid/eSCL/ScanJobs/id",
        "http://scanner:443/eSCL/ScanJobs/id",
        "https://scanner:444/eSCL/ScanJobs/id",
        "https://scanner:no/eSCL/ScanJobs/id",
        "https://user@scanner/eSCL/ScanJobs/id",
        "/other/id",
        "/eSCL/ScanJobs/id?query=1",
    ],
)
def test_foreign_or_invalid_job_location_rejected(location):
    client = Client("https://scanner/eSCL/", "a" * 64)
    with pytest.raises(ProtocolError):
        client.job_path(location)


@pytest.mark.parametrize(
    "location", ["ScanJobs/id", "/eSCL/ScanJobs/id", "https://scanner:443/eSCL/ScanJobs/id"]
)
def test_absolute_relative_location_and_colon_pin(location):
    client = Client("https://scanner/eSCL/", ":".join(["aa"] * 32))
    assert client.job_path(location) == "/eSCL/ScanJobs/id"
    assert client.context.minimum_version.name == "TLSv1_2"
    assert not client.context.check_hostname


@pytest.mark.parametrize(
    "failure",
    [
        "xml",
        "xml_size",
        "status_timeout",
        "never_terminal",
        "delete_error",
        "transport_after_document",
    ],
)
def test_after_create_failure_always_deletes(tmp_path, tls_material, monkeypatch, failure):
    spool, state = tmp_path / "spool", tmp_path / "state"
    spool.mkdir()
    state.mkdir()
    scenario = e1_one_sheet(delay=0.03)
    original = escl_sim.make_scanner_status_xml

    def status_xml(*args, **kwargs):
        active = kwargs.get("job_info") is not None
        if active:
            if failure == "xml":
                return "<bad>"
            if failure == "xml_size":
                return "x" * (1024 * 1024 + 1)
            if failure == "status_timeout":
                time.sleep(2)
        return original(*args, **kwargs)

    monkeypatch.setattr(escl_sim, "make_scanner_status_xml", status_xml)
    if failure == "never_terminal":
        scenario.timeline = [TimelineStep("Processing", 1, "ScannerAdfProcessing")]
    if failure == "delete_error":
        scenario.delete_status = 500
    if failure == "transport_after_document":
        scenario.next_documents.append(escl_sim.StatusResponse(status=500))
    with EsclSimulator(scenario, tls_material) as sim:
        report = escl_pull(
            sim.url,
            spool,
            state,
            pin=tls_material.fingerprint_sha256,
            timeout=1,
            document_timeout=10,
            poll_interval=0.005,
            mode="limits-only",
        )
        assert report.outcome == "failed", report
        assert report.reason == "transport_error"
        assert any(r.method == "DELETE" for r in sim.requests)
        assert not list(spool.iterdir())
        assert all(r.reason == "transport_error" for r in report.quarantine_receipts)


@pytest.mark.parametrize(
    "path",
    [
        "/eSCL/ScanJobs/..",
        "/eSCL/ScanJobs/.",
        "/eSCL/ScanJobs/%2e%2e",
        "/eSCL/ScanJobs/a/../b",
    ],
)
@pytest.mark.parametrize("source", ["Location", "JobUri"])
def test_traversal_job_paths_rejected(monkeypatch, path, source):
    client = Client("https://scanner/eSCL/", "a" * 64)
    if source == "Location":

        @contextmanager
        def request(*args, **kwargs):
            yield SimpleNamespace(status=201, getheader=lambda _: path)

        monkeypatch.setattr(client, "request", request)

        def action():
            return client.create(scan_settings(False, 300, "grayscale"))
    else:
        status = parse_status(
            make_scanner_status_xml(
                "Idle", "ScannerAdfEmpty", (path, "Completed", 1, None)
            ).encode()
        )
        monkeypatch.setattr(client, "status", lambda *_: status)
        action = Evidence(client, "/eSCL/ScanJobs/id", 1).observe
    with pytest.raises(ProtocolError, match="Unsafe job"):
        action()


def test_retry_after_capped(tmp_path, tls_material, monkeypatch):
    from iceshelf_capture.escl_protocol import Client
    from tests.escl_sim import retries_503_then_success

    sleeps = []
    monkeypatch.setattr("iceshelf_capture.escl_protocol.time.sleep", sleeps.append)
    with EsclSimulator(retries_503_then_success(retries=1, retry_after=99999), tls_material) as sim:
        client = Client(sim.url, tls_material.fingerprint_sha256, retry_cap=0.01)
        job = client.create(scan_settings(False, 300, "grayscale"))
        try:
            with client.request("GET", job + "/NextDocument", document=True) as response:
                assert response.status == 200
                assert response.read()
        finally:
            client.delete(job)
    assert sleeps == [0.01]


def test_a_helper_thread_starts_with_the_stop_signals_blocked():
    """#210: the kernel then delivers SIGINT and SIGTERM to the main thread, never a helper."""

    def mask():
        return signal.pthread_sigmask(signal.SIG_BLOCK, ())

    before = mask()
    seen = []
    thread = threading.Thread(target=lambda: seen.append(mask()))
    start_helper_thread(thread)
    thread.join()
    assert {signal.SIGINT, signal.SIGTERM} <= seen[0]
    assert mask() == before
    # A failed start restores the starter's mask as well.
    with pytest.raises(ProtocolError):
        start_helper_thread(thread)
    assert mask() == before
