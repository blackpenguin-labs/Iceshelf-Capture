"""Self-tests for the eSCL scanner simulator."""

from __future__ import annotations

import io
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

import pikepdf
import pytest

from tests.escl_sim import (
    EsclSimulator,
    TlsMaterial,
    blocking_next_document,
    e1_one_sheet,
    e2_duplex_stack,
    e3_panel_cancel,
    e6_empty_adf,
    images_completed_mismatch,
    jam_or_multipick_adf,
    make_tls_material,
    malformed_scanner_status,
    oversized_document,
    parse_scan_settings,
    retries_503_then_success,
    synthetic_pdf,
    two_documents_in_job,
)

# Reference sample scan settings XML
SAMPLE_SCAN_SETTINGS = (
    b'<?xml version="1.0" encoding="UTF-8"?>\n'
    b'<scan:ScanSettings xmlns:scan="http://schemas.hp.com/imaging/escl/2011/05/03" '
    b'xmlns:pwg="http://www.pwg.org/schemas/2010/12/sm">\n'
    b"  <pwg:Version>2.0</pwg:Version>\n"
    b"  <pwg:InputSource>Feeder</pwg:InputSource>\n"
    b"  <scan:Duplex>true</scan:Duplex>\n"
    b"  <scan:XResolution>300</scan:XResolution>\n"
    b"  <scan:YResolution>300</scan:YResolution>\n"
    b"  <scan:ColorMode>Grayscale8</scan:ColorMode>\n"
    b"  <pwg:DocumentFormat>application/pdf</pwg:DocumentFormat>\n"
    b"  <scan:DocumentFormatExt>application/pdf</scan:DocumentFormatExt>\n"
    b"</scan:ScanSettings>\n"
)


def _client_ctx(tls: TlsMaterial) -> ssl.SSLContext:
    return ssl.create_default_context(cafile=str(tls.cert_path))


def _get(url: str, ctx: ssl.SSLContext) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=5.0) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as err:
        return err.code, dict(err.headers), err.read()


def _post(
    url: str, data: bytes, ctx: ssl.SSLContext, headers: dict[str, str] | None = None
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=data, method="POST")
    if headers:
        for k, v in headers.items():
            req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=5.0) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as err:
        return err.code, dict(err.headers), err.read()


def _delete(url: str, ctx: ssl.SSLContext) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, method="DELETE")
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=5.0) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as err:
        return err.code, dict(err.headers), err.read()


def test_tls_material_and_fixtures(
    tmp_path: Path, tls_material: TlsMaterial, other_tls_material: TlsMaterial
) -> None:
    mat = make_tls_material(tmp_path)
    assert mat.cert_path.is_file()
    assert mat.key_path.is_file()
    assert len(mat.fingerprint_sha256) == 64
    assert mat.fingerprint_sha256.lower() == mat.fingerprint_sha256

    assert tls_material.cert_path.is_file()
    assert other_tls_material.cert_path.is_file()
    assert tls_material.fingerprint_sha256 != other_tls_material.fingerprint_sha256


def test_synthetic_pdf() -> None:
    data1 = synthetic_pdf(1)
    with pikepdf.open(io.BytesIO(data1)) as pdf:
        assert len(pdf.pages) == 1
        box = pdf.pages[0].mediabox
        assert float(box[2]) > 500 and float(box[3]) > 800

    data3 = synthetic_pdf(3)
    with pikepdf.open(io.BytesIO(data3)) as pdf:
        assert len(pdf.pages) == 3


def test_parse_scan_settings() -> None:
    settings = parse_scan_settings(SAMPLE_SCAN_SETTINGS)
    assert settings.input_source == "Feeder"
    assert settings.duplex is True
    assert settings.x_resolution == 300
    assert settings.y_resolution == 300
    assert settings.color_mode == "Grayscale8"
    assert settings.document_format == "application/pdf"
    assert settings.document_format_ext == "application/pdf"


def test_scenario_e1_one_sheet(tls_material: TlsMaterial) -> None:
    ctx = _client_ctx(tls_material)
    with EsclSimulator(e1_one_sheet(delay=0.02), tls_material) as sim:
        # 1. Capabilities
        status, headers, body = _get(f"{sim.url}/eSCL/ScannerCapabilities", ctx)
        assert status == 200
        assert b"AdfSimplexInputCaps" in body and b"AdfDuplexInputCaps" in body

        # 2. Status before job
        status, _, body = _get(f"{sim.url}/eSCL/ScannerStatus", ctx)
        assert status == 200
        assert b"<pwg:State>Idle</pwg:State>" in body
        assert b"<scan:AdfState>ScannerAdfLoaded</scan:AdfState>" in body
        assert b"<scan:Jobs/>" in body

        # 3. Create job
        status, headers, _ = _post(
            f"{sim.url}/eSCL/ScanJobs",
            SAMPLE_SCAN_SETTINGS,
            ctx,
            {"Content-Type": "text/xml"},
        )
        assert status == 201
        job_path = headers["Location"]
        assert job_path.startswith("/eSCL/ScanJobs/")

        # 4. NextDocument (first call serves 1 page PDF)
        status, headers, doc_bytes = _get(f"{sim.url}{job_path}/NextDocument", ctx)
        assert status == 200
        assert headers.get("Content-Type") == "application/pdf"
        with pikepdf.open(io.BytesIO(doc_bytes)) as pdf:
            assert len(pdf.pages) == 1

        # 5. Status after job
        status, _, body = _get(f"{sim.url}/eSCL/ScannerStatus", ctx)
        assert status == 200
        assert b"<pwg:JobState>Completed</pwg:JobState>" in body
        assert b"<pwg:ImagesCompleted>1</pwg:ImagesCompleted>" in body
        assert b"<scan:AdfState>ScannerAdfEmpty</scan:AdfState>" in body

        # 6. NextDocument exhausted -> 404
        status, _, _ = _get(f"{sim.url}{job_path}/NextDocument", ctx)
        assert status == 404

        # 7. DELETE job -> 404
        status, _, _ = _delete(f"{sim.url}{job_path}", ctx)
        assert status == 404


def test_scenario_e2_duplex_stack(tls_material: TlsMaterial) -> None:
    ctx = _client_ctx(tls_material)
    with EsclSimulator(e2_duplex_stack(sheets=4, delay=0.0), tls_material) as sim:
        status, headers, _ = _post(f"{sim.url}/eSCL/ScanJobs", SAMPLE_SCAN_SETTINGS, ctx)
        assert status == 201
        job_path = headers["Location"]

        status, _, doc_bytes = _get(f"{sim.url}{job_path}/NextDocument", ctx)
        assert status == 200
        with pikepdf.open(io.BytesIO(doc_bytes)) as pdf:
            assert len(pdf.pages) == 8

        status, _, body = _get(f"{sim.url}/eSCL/ScannerStatus", ctx)
        assert b"<pwg:JobState>Completed</pwg:JobState>" in body
        assert b"<pwg:ImagesCompleted>8</pwg:ImagesCompleted>" in body


def test_scenario_e2_poll_advancement(tls_material: TlsMaterial) -> None:
    ctx = _client_ctx(tls_material)
    with EsclSimulator(e2_duplex_stack(sheets=2, advance_on_poll=True), tls_material) as sim:
        status, headers, _ = _post(f"{sim.url}/eSCL/ScanJobs", SAMPLE_SCAN_SETTINGS, ctx)
        assert status == 201
        # Polling advances images_completed: 1, 2, 3, 4
        for img in range(1, 5):
            _, _, body = _get(f"{sim.url}/eSCL/ScannerStatus", ctx)
            assert f"<pwg:ImagesCompleted>{img}</pwg:ImagesCompleted>".encode() in body


def test_scenario_e3_panel_cancel(tls_material: TlsMaterial) -> None:
    ctx = _client_ctx(tls_material)
    with EsclSimulator(e3_panel_cancel(cancel_delay=0.0), tls_material) as sim:
        status, headers, _ = _post(f"{sim.url}/eSCL/ScanJobs", SAMPLE_SCAN_SETTINGS, ctx)
        assert status == 201
        job_path = headers["Location"]

        status, _, _ = _get(f"{sim.url}{job_path}/NextDocument", ctx)
        assert status == 404

        status, _, body = _get(f"{sim.url}/eSCL/ScannerStatus", ctx)
        assert b"<pwg:JobState>Canceled</pwg:JobState>" in body
        assert b"<pwg:ImagesCompleted>0</pwg:ImagesCompleted>" in body


def test_scenario_e6_empty_adf(tls_material: TlsMaterial) -> None:
    ctx = _client_ctx(tls_material)
    with EsclSimulator(e6_empty_adf(), tls_material) as sim:
        status, _, body = _get(f"{sim.url}/eSCL/ScannerStatus", ctx)
        assert b"<scan:AdfState>ScannerAdfEmpty</scan:AdfState>" in body

        status, headers, _ = _post(f"{sim.url}/eSCL/ScanJobs", SAMPLE_SCAN_SETTINGS, ctx)
        assert status == 201
        job_path = headers["Location"]

        status, _, _ = _get(f"{sim.url}{job_path}/NextDocument", ctx)
        assert status == 404

        status, _, body = _get(f"{sim.url}/eSCL/ScannerStatus", ctx)
        assert b"<pwg:JobState>Aborted</pwg:JobState>" in body
        assert b"<pwg:ImagesCompleted>0</pwg:ImagesCompleted>" in body


def test_blocking_next_document_concurrent_polling(tls_material: TlsMaterial) -> None:
    ctx = _client_ctx(tls_material)
    with EsclSimulator(blocking_next_document(delay=3.0, pages=1), tls_material) as sim:
        status, headers, _ = _post(f"{sim.url}/eSCL/ScanJobs", SAMPLE_SCAN_SETTINGS, ctx)
        assert status == 201
        job_path = headers["Location"]

        result: list[int] = []

        def fetch_doc() -> None:
            code, _, _ = _get(f"{sim.url}{job_path}/NextDocument", ctx)
            result.append(code)

        t = threading.Thread(target=fetch_doc)
        t.start()

        # Concurrent poll while NextDocument is blocked
        assert sim.next_document_entered.wait(10)
        t0 = time.monotonic()
        poll_status, _, poll_body = _get(f"{sim.url}/eSCL/ScannerStatus", ctx)
        t_poll = time.monotonic() - t0

        assert t_poll < 2.0, f"ScannerStatus blocked for {t_poll:.2f}s"
        assert poll_status == 200
        assert b"<pwg:JobState>Processing</pwg:JobState>" in poll_body

        t.join(timeout=10.0)
        assert result == [200]


def test_503_retries_then_success(tls_material: TlsMaterial) -> None:
    ctx = _client_ctx(tls_material)
    with EsclSimulator(retries_503_then_success(retries=2, retry_after=1), tls_material) as sim:
        status, headers, _ = _post(f"{sim.url}/eSCL/ScanJobs", SAMPLE_SCAN_SETTINGS, ctx)
        job_path = headers["Location"]

        # Retry 1
        s1, h1, _ = _get(f"{sim.url}{job_path}/NextDocument", ctx)
        assert s1 == 503
        assert h1.get("Retry-After") == "1"

        # Retry 2
        s2, h2, _ = _get(f"{sim.url}{job_path}/NextDocument", ctx)
        assert s2 == 503
        assert h2.get("Retry-After") == "1"

        # Success
        s3, _, doc = _get(f"{sim.url}{job_path}/NextDocument", ctx)
        assert s3 == 200
        assert doc.startswith(b"%PDF")

        # Exhausted
        s4, _, _ = _get(f"{sim.url}{job_path}/NextDocument", ctx)
        assert s4 == 404


def test_delete_returns_404_and_custom(tls_material: TlsMaterial) -> None:
    ctx = _client_ctx(tls_material)
    # Default 404
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        status, headers, _ = _post(f"{sim.url}/eSCL/ScanJobs", SAMPLE_SCAN_SETTINGS, ctx)
        job_path = headers["Location"]
        s, _, _ = _delete(f"{sim.url}{job_path}", ctx)
        assert s == 404

    # Configured 200
    custom_scen = e1_one_sheet()
    custom_scen.delete_status = 200
    with EsclSimulator(custom_scen, tls_material) as sim:
        status, headers, _ = _post(f"{sim.url}/eSCL/ScanJobs", SAMPLE_SCAN_SETTINGS, ctx)
        job_path = headers["Location"]
        s, _, _ = _delete(f"{sim.url}{job_path}", ctx)
        assert s == 200


def test_request_logging_records_host_and_body(tls_material: TlsMaterial) -> None:
    ctx = _client_ctx(tls_material)
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        _get(f"{sim.url}/eSCL/ScannerCapabilities", ctx)
        _post(f"{sim.url}/eSCL/ScanJobs", SAMPLE_SCAN_SETTINGS, ctx)

        reqs = sim.requests
        assert len(reqs) == 2

        # Verify Host header captured
        cap_req = reqs[0]
        assert cap_req.method == "GET"
        assert cap_req.path == "/eSCL/ScannerCapabilities"
        assert "Host" in cap_req.headers
        assert "127.0.0.1" in cap_req.headers["Host"]

        # Verify POST body captured
        post_req = reqs[1]
        assert post_req.method == "POST"
        assert post_req.path == "/eSCL/ScanJobs"
        assert post_req.body == SAMPLE_SCAN_SETTINGS
        assert sim.scan_settings is not None
        assert sim.scan_settings.input_source == "Feeder"


def test_oversized_streaming(tls_material: TlsMaterial) -> None:
    ctx = _client_ctx(tls_material)
    target_bytes = 1024 * 1024  # 1 MiB for fast test
    scen = oversized_document(total_bytes=target_bytes, chunk_size=32 * 1024)

    with EsclSimulator(scen, tls_material) as sim:
        status, headers, _ = _post(f"{sim.url}/eSCL/ScanJobs", SAMPLE_SCAN_SETTINGS, ctx)
        job_path = headers["Location"]

        req = urllib.request.Request(f"{sim.url}{job_path}/NextDocument")
        with urllib.request.urlopen(req, context=ctx, timeout=5.0) as resp:
            assert resp.status == 200
            assert resp.headers.get("Content-Length") == str(target_bytes)
            total_read = 0
            while chunk := resp.read(64 * 1024):
                total_read += len(chunk)
            assert total_read == target_bytes


def test_shutdown_during_delay_returns_promptly(tls_material: TlsMaterial) -> None:
    ctx = _client_ctx(tls_material)
    sim = EsclSimulator(blocking_next_document(delay=60.0), tls_material)
    sim.start()

    status, headers, _ = _post(f"{sim.url}/eSCL/ScanJobs", SAMPLE_SCAN_SETTINGS, ctx)
    job_path = headers["Location"]

    def bg_request() -> None:
        try:
            _get(f"{sim.url}{job_path}/NextDocument", ctx)
        except Exception:
            pass

    t = threading.Thread(target=bg_request)
    t.start()
    assert sim.next_document_entered.wait(10)

    t0 = time.monotonic()
    sim.stop()
    shutdown_time = time.monotonic() - t0

    t.join(timeout=10.0)
    assert shutdown_time < 10.0, f"Shutdown took {shutdown_time:.2f}s"


def test_variant_scenarios(tls_material: TlsMaterial) -> None:
    ctx = _client_ctx(tls_material)

    # 1. Malformed ScannerStatus
    with EsclSimulator(malformed_scanner_status(), tls_material) as sim:
        _, _, body = _get(f"{sim.url}/eSCL/ScannerStatus", ctx)
        with pytest.raises(ET.ParseError):
            ET.fromstring(body)

    # 2. Images completed mismatch
    with EsclSimulator(
        images_completed_mismatch(pdf_pages=1, reported_images=7), tls_material
    ) as sim:
        _, headers, _ = _post(f"{sim.url}/eSCL/ScanJobs", SAMPLE_SCAN_SETTINGS, ctx)
        job_path = headers["Location"]
        _, _, doc = _get(f"{sim.url}{job_path}/NextDocument", ctx)
        with pikepdf.open(io.BytesIO(doc)) as pdf:
            assert len(pdf.pages) == 1
        _, _, body = _get(f"{sim.url}/eSCL/ScannerStatus", ctx)
        assert b"<pwg:ImagesCompleted>7</pwg:ImagesCompleted>" in body

    # 3. Multipick / Jam AdfState
    with EsclSimulator(jam_or_multipick_adf("ScannerAdfMultipickDetected"), tls_material) as sim:
        _, headers, _ = _post(f"{sim.url}/eSCL/ScanJobs", SAMPLE_SCAN_SETTINGS, ctx)
        _, _, body = _get(f"{sim.url}/eSCL/ScannerStatus", ctx)
        assert b"<scan:AdfState>ScannerAdfMultipickDetected</scan:AdfState>" in body

    # 4. Two documents in one job
    with EsclSimulator(two_documents_in_job(pages1=1, pages2=2), tls_material) as sim:
        _, headers, _ = _post(f"{sim.url}/eSCL/ScanJobs", SAMPLE_SCAN_SETTINGS, ctx)
        job_path = headers["Location"]
        s1, _, d1 = _get(f"{sim.url}{job_path}/NextDocument", ctx)
        assert s1 == 200
        with pikepdf.open(io.BytesIO(d1)) as pdf:
            assert len(pdf.pages) == 1
        s2, _, d2 = _get(f"{sim.url}{job_path}/NextDocument", ctx)
        assert s2 == 200
        with pikepdf.open(io.BytesIO(d2)) as pdf:
            assert len(pdf.pages) == 2
        s3, _, _ = _get(f"{sim.url}{job_path}/NextDocument", ctx)
        assert s3 == 404
