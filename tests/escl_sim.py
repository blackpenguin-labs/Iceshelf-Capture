"""Local eSCL scanner simulator for replay of device behaviour in tests."""

from __future__ import annotations

import re
import ssl
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, NamedTuple

from tests.escl_sim_scenarios import (
    blocking_next_document,
    e1_one_sheet,
    e2_duplex_stack,
    e3_panel_cancel,
    e6_empty_adf,
    images_completed_mismatch,
    jam_or_multipick_adf,
    malformed_scanner_status,
    oversized_document,
    retries_503_then_success,
    two_documents_in_job,
)
from tests.escl_sim_types import (
    PWG_NS,
    SCAN_NS,
    DocumentResponse,
    NextDocumentResponse,
    ScanSettings,
    Scenario,
    SheetResponse,
    StatusResponse,
    StreamingResponse,
    TimelineStep,
    TlsMaterial,
    TruncatedResponse,
    make_tls_material,
    parse_scan_settings,
    sheet_pdf,
    synthetic_pdf,
)
from tests.escl_sim_xml import make_scanner_capabilities_xml, make_scanner_status_xml

__all__ = [
    "PWG_NS",
    "SCAN_NS",
    "DocumentResponse",
    "EsclSimulator",
    "NextDocumentResponse",
    "RecordedRequest",
    "ScanSettings",
    "Scenario",
    "SheetResponse",
    "StatusResponse",
    "StreamingResponse",
    "TimelineStep",
    "TlsMaterial",
    "TruncatedResponse",
    "blocking_next_document",
    "e1_one_sheet",
    "e2_duplex_stack",
    "e3_panel_cancel",
    "e6_empty_adf",
    "images_completed_mismatch",
    "jam_or_multipick_adf",
    "make_scanner_capabilities_xml",
    "make_scanner_status_xml",
    "make_tls_material",
    "malformed_scanner_status",
    "oversized_document",
    "parse_scan_settings",
    "retries_503_then_success",
    "sheet_pdf",
    "synthetic_pdf",
    "two_documents_in_job",
]


class RecordedRequest(NamedTuple):
    """Thread-safe snapshot of a recorded incoming HTTP request."""

    method: str
    path: str
    headers: dict[str, str]
    body: bytes | None


class EsclRequestHandler(BaseHTTPRequestHandler):
    """HTTP request handler executing scenario responses for eSCL requests."""

    server: EsclHTTPServer

    def log_message(self, format: str, *args: Any) -> None:
        """Suppress default stderr request logging."""

    @property
    def sim(self) -> EsclSimulator:
        return self.server.simulator

    def _record_request(self, body: bytes | None) -> None:
        headers_dict = dict(self.headers)
        if "host" in headers_dict and "Host" not in headers_dict:
            headers_dict["Host"] = headers_dict["host"]
        elif "Host" in headers_dict and "host" not in headers_dict:
            headers_dict["host"] = headers_dict["Host"]

        req = RecordedRequest(method=self.command, path=self.path, headers=headers_dict, body=body)
        with self.sim._lock:
            self.sim._requests.append(req)

    def do_GET(self) -> None:
        self._record_request(None)
        path = urllib.parse.urlparse(self.path).path

        if path == "/eSCL/ScannerCapabilities":
            body = (
                b"<scan:ScannerCapabilities><broken"
                if self.sim.scenario.malformed_capabilities_xml
                else make_scanner_capabilities_xml().encode("utf-8")
            )
            self._send_bytes(200, "text/xml; charset=utf-8", body)
            return

        if path == "/eSCL/ScannerStatus":
            scripted = self.sim._pop_status_response()
            if scripted is not None:
                self._send_status_response(scripted)
                return
            if self.sim.scenario.malformed_scanner_status_xml:
                body = b"<scan:ScannerStatus><broken"
            else:
                step = self.sim.get_current_timeline_step()
                if step is None:
                    body = make_scanner_status_xml(
                        pwg_state=self.sim.scenario.initial_pwg_state,
                        adf_state=self.sim.scenario.initial_adf_state,
                        job_info=None,
                    ).encode("utf-8")
                else:
                    job_uri = f"/eSCL/ScanJobs/{self.sim._job_uuid}"
                    body = make_scanner_status_xml(
                        pwg_state=step.pwg_state,
                        adf_state=step.adf_state,
                        job_info=(
                            job_uri,
                            step.job_state,
                            step.images_completed,
                            step.job_state_reasons,
                        ),
                        duplicate_job_info=self.sim.scenario.duplicate_job_info,
                    ).encode("utf-8")
            self._send_bytes(200, "text/xml; charset=utf-8", body)
            return

        match = re.fullmatch(r"/eSCL/ScanJobs/([^/]+)/NextDocument", path)
        if match:
            with self.sim._lock:
                active_job = self.sim._job_uuid
            if match.group(1) != active_job:
                self.send_error(404, "Job Not Found")
                return
            self._handle_next_document()
            return

        self.send_error(404, "Not Found")

    def _send_status_response(self, resp: StatusResponse) -> None:
        if resp.delay > 0.0 and self.sim._shutdown_event.wait(timeout=resp.delay):
            return
        self.send_response(resp.status)
        for k, v in (resp.headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(resp.body)))
        self.end_headers()
        if resp.body:
            self.wfile.write(resp.body)

    def _send_truncated(self, resp: TruncatedResponse) -> None:
        if resp.delay > 0.0 and self.sim._shutdown_event.wait(timeout=resp.delay):
            return
        with self.sim._lock:
            self.sim._documents_served += 1
        if resp.chunked:
            self.protocol_version = "HTTP/1.1"
        self.send_response(200)
        self.send_header("Content-Type", resp.content_type)
        if resp.chunked:
            self.send_header("Transfer-Encoding", "chunked")
        elif resp.declared_length is not None:
            self.send_header("Content-Length", str(resp.declared_length))
        self.end_headers()
        payload = (
            f"{len(resp.data):x}\r\n".encode("ascii") + resp.data + b"\r\n"
            if resp.chunked
            else resp.data
        )
        self.wfile.write(payload)
        self.wfile.flush()
        self.close_connection = True

    def _send_bytes(self, status: int, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle_next_document(self) -> None:
        self.sim.next_document_entered.set()
        with self.sim._lock:
            if self.sim._next_doc_index >= len(self.sim.scenario.next_documents):
                resp: NextDocumentResponse | None = None
            else:
                resp = self.sim.scenario.next_documents[self.sim._next_doc_index]
                self.sim._next_doc_index += 1

        if resp is None:
            self.send_error(404, "No more documents")
            return

        if isinstance(resp, DocumentResponse):
            if resp.delay > 0.0:
                if self.sim._shutdown_event.wait(timeout=resp.delay):
                    return
            with self.sim._lock:
                self.sim._documents_served += 1
            self.send_response(200)
            self.send_header("Content-Type", resp.content_type)
            self.send_header("Content-Length", str(len(resp.data)))
            if resp.headers:
                for k, v in resp.headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(resp.data)
            return

        if isinstance(resp, SheetResponse):
            with self.sim._lock:
                self.sim._documents_served += 1
                settings = self.sim._scan_settings
            data = sheet_pdf(settings, resp.pages)
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        if isinstance(resp, StatusResponse):
            self._send_status_response(resp)
            return

        if isinstance(resp, TruncatedResponse):
            self._send_truncated(resp)
            return

        if isinstance(resp, StreamingResponse):
            if resp.delay > 0.0:
                if self.sim._shutdown_event.wait(timeout=resp.delay):
                    return
            with self.sim._lock:
                self.sim._documents_served += 1
            self.send_response(200)
            self.send_header("Content-Type", resp.content_type)
            self.send_header("Content-Length", str(resp.total_bytes))
            if resp.headers:
                for k, v in resp.headers.items():
                    self.send_header(k, v)
            self.end_headers()

            chunk_len = min(resp.chunk_size, 65536)
            chunk = b"\0" * chunk_len
            remaining = resp.total_bytes
            try:
                while remaining > 0 and not self.sim._shutdown_event.is_set():
                    to_send = min(remaining, chunk_len)
                    self.wfile.write(chunk[:to_send])
                    remaining -= to_send
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ssl.SSLEOFError):
                pass
            return

        self.send_error(404, "Unsupported response type")

    def do_POST(self) -> None:
        content_length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(content_length) if content_length > 0 else b""
        self._record_request(body)
        parsed = urllib.parse.urlparse(self.path)

        if parsed.path == "/eSCL/ScanJobs":
            settings = parse_scan_settings(body)
            new_job_id = uuid.uuid4().hex
            with self.sim._lock:
                self.sim._scan_settings = settings
                self.sim._job_uuid = new_job_id
                self.sim._job_start_time = time.monotonic()
                self.sim._documents_served = 0
                self.sim._polls_count = 0
                self.sim._current_step_index = 0
                self.sim._next_doc_index = 0
                create_status = self.sim.scenario.create_job_status
                headers_to_send = dict(self.sim.scenario.create_job_headers or {})

            if create_status == 201 and not self.sim.scenario.omit_create_location:
                headers_to_send["Location"] = (
                    self.sim.scenario.create_job_location
                    if self.sim.scenario.create_job_location is not None
                    else f"/eSCL/ScanJobs/{new_job_id}"
                )
            if self.sim.scenario.swap_tls_after_create is not None:
                self.sim._set_tls(self.sim.scenario.swap_tls_after_create)
            self.send_response(create_status)
            for k, v in headers_to_send.items():
                self.send_header(k, v)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        self.send_error(404, "Not Found")

    def do_DELETE(self) -> None:
        self._record_request(None)
        parsed = urllib.parse.urlparse(self.path)
        if re.fullmatch(r"/eSCL/ScanJobs/([^/]+)", parsed.path):
            with self.sim._lock:
                status = self.sim.scenario.delete_status
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_error(404, "Not Found")


class EsclHTTPServer(ThreadingHTTPServer):
    """Threading HTTP server carrying reference to the simulator instance."""

    simulator: EsclSimulator
    daemon_threads = True

    def get_request(self) -> tuple[Any, Any]:
        conn, addr = super().get_request()
        try:
            return self.simulator._ssl_context().wrap_socket(conn, server_side=True), addr
        except BaseException:
            conn.close()
            raise


class EsclSimulator:
    """eSCL Scanner simulator context manager wrapping ThreadingHTTPServer with TLS."""

    def __init__(self, scenario: Scenario, tls: TlsMaterial):
        self.scenario = scenario
        self.tls = tls
        self._server: EsclHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._requests: list[RecordedRequest] = []
        self._scan_settings: ScanSettings | None = None
        self._job_uuid: str | None = None
        self._job_start_time: float | None = None
        self._polls_count: int = 0
        self._documents_served: int = 0
        self._current_step_index: int = 0
        self._next_doc_index: int = 0
        self._status_index: int = 0
        self._ssl_ctx: ssl.SSLContext = self._make_ssl_context(tls)
        self._shutdown_event = threading.Event()
        self.next_document_entered = threading.Event()
        self._port: int = 0

    @staticmethod
    def _make_ssl_context(tls: TlsMaterial) -> ssl.SSLContext:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(certfile=str(tls.cert_path), keyfile=str(tls.key_path))
        return ctx

    def _ssl_context(self) -> ssl.SSLContext:
        with self._lock:
            return self._ssl_ctx

    def _set_tls(self, tls: TlsMaterial) -> None:
        ctx = self._make_ssl_context(tls)
        with self._lock:
            self._ssl_ctx = ctx

    def _pop_status_response(self) -> StatusResponse | None:
        with self._lock:
            if self._status_index < len(self.scenario.status_responses):
                resp = self.scenario.status_responses[self._status_index]
                self._status_index += 1
                return resp
            return None

    def start(self) -> EsclSimulator:
        """Start the simulated HTTPS server in a background daemon thread."""
        self._server = EsclHTTPServer(("127.0.0.1", 0), EsclRequestHandler)
        self._server.simulator = self
        self._port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        """Stop server and signal pending handlers to abort immediately."""
        self._shutdown_event.set()
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=10.0)

    def __enter__(self) -> EsclSimulator:
        return self.start()

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.stop()

    @property
    def url(self) -> str:
        """Return base HTTPS URL of the simulator."""
        return f"https://127.0.0.1:{self._port}"

    @property
    def job_url(self) -> str | None:
        """Return full URL of the active job, or None if no job was created."""
        with self._lock:
            if self._job_uuid:
                return f"{self.url}/eSCL/ScanJobs/{self._job_uuid}"
            return None

    @property
    def requests(self) -> list[RecordedRequest]:
        """Return thread-safe list of recorded incoming requests."""
        with self._lock:
            return list(self._requests)

    @property
    def scan_settings(self) -> ScanSettings | None:
        """Return parsed scan settings from the most recent POST /eSCL/ScanJobs."""
        with self._lock:
            return self._scan_settings

    def get_current_timeline_step(self) -> TimelineStep | None:
        """Advance and return the active TimelineStep according to the scenario rule."""
        with self._lock:
            if not self._job_uuid or not self.scenario.timeline:
                return None

            if self.scenario.advance_on_poll:
                step = self.scenario.timeline[self._current_step_index]
                self._current_step_index = min(
                    self._current_step_index + 1,
                    len(self.scenario.timeline) - 1,
                )
                return step

            elapsed = time.monotonic() - (self._job_start_time or 0.0)
            polls = self._polls_count
            self._polls_count += 1
            docs = self._documents_served

            active_step = self.scenario.timeline[0]
            for step in self.scenario.timeline:
                time_ok = elapsed >= step.at_seconds
                docs_ok = step.after_documents is None or docs >= step.after_documents
                polls_ok = step.after_polls is None or polls >= step.after_polls
                if time_ok and docs_ok and polls_ok:
                    active_step = step
            return active_step
