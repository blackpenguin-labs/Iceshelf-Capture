"""Pinned HTTPS transport and strict, bounded eSCL XML contracts (stdlib only)."""

import hashlib
import hmac
import http.client
import math
import re
import signal
import socket
import ssl
import threading
import time
import xml.etree.ElementTree as ET
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin, urlsplit
from xml.sax.saxutils import escape

from iceshelf_capture.errors import CaptureError

SCAN = "http://schemas.hp.com/imaging/escl/2011/05/03"
PWG = "http://www.pwg.org/schemas/2010/12/sm"
# Prefix of namespaced keyword values such as ``escl:ThreeHundredthsOfInches``; same URI as SCAN.
ESCL = SCAN
NS = {"scan": SCAN, "pwg": PWG}
# Scan region unit: 1/300 inch, independent of the requested resolution (eSCL/PWG semantics).
REGION_UNITS = "escl:ThreeHundredthsOfInches"
# Upper bounds in 1/300 inch: 12 in wide (beyond A3 short edge) and 120 in long for the feeder.
MAX_REGION_WIDTH = 3600
MAX_REGION_HEIGHT = 36000
XML_LIMIT = 1024 * 1024
TERMINAL = {"Completed", "Canceled", "Aborted"}
# Unknown states also fail closed; these names make known device faults explicit.
ADF_FAULTS = {
    "ScannerAdfJam",
    "ScannerAdfMispick",
    "ScannerAdfMultipickDetected",
    "ScannerAdfDoorOpen",
    "ScannerAdfCoverOpen",
    "ScannerAdfError",
}
ADF_SAFE = {"ScannerAdfLoaded", "ScannerAdfEmpty", "ScannerAdfProcessing"}


class ProtocolError(CaptureError):
    """Transport, pin, or protocol evidence could not be established."""


class Interrupted(ProtocolError):
    """A stop signal. The handler of escl-pull raises it once and ignores later signals."""


JOB_MAY_REMAIN = "The scan job may remain on the device."
# The stop signals of escl-pull and escl-queue (cli_escl.py).
STOP_SIGNALS = frozenset({signal.SIGINT, signal.SIGTERM})


def _retry_after(value: str) -> float:
    """The seconds a ``Retry-After`` header names, as a number or a date."""
    for seconds in (float, lambda date: parsedate_to_datetime(date).timestamp() - time.time()):
        try:
            return seconds(value)
        except Interrupted:  # a ValueError too, as every CaptureError
            raise
        except (ValueError, TypeError, OverflowError):
            pass
    return 0.1


class StopSignals:
    """Blocks the stop signals in this thread for the block it guards.

    A blocked signal stays pending. The handler runs when the block ends, or in the part that
    ``allowed`` encloses, and what it raises leaves from there and from no other line.
    """

    def __enter__(self) -> "StopSignals":
        self.previous = signal.pthread_sigmask(signal.SIG_BLOCK, ())
        try:
            # Python runs the handler of a signal that has already arrived in this call.
            signal.pthread_sigmask(signal.SIG_BLOCK, STOP_SIGNALS)
        except BaseException:
            signal.pthread_sigmask(signal.SIG_SETMASK, self.previous)
            raise
        return self

    def __exit__(self, *_exc) -> None:
        signal.pthread_sigmask(signal.SIG_SETMASK, self.previous)

    @contextmanager
    def allowed(self):
        try:
            signal.pthread_sigmask(signal.SIG_SETMASK, self.previous)
            yield
        finally:
            signal.pthread_sigmask(signal.SIG_BLOCK, STOP_SIGNALS)


def start_helper_thread(thread: threading.Thread) -> None:
    """Start ``thread`` with the stop signals blocked in it, so only the main thread takes them.

    CPython runs a Python signal handler in the main thread only, and Linux delivers a
    process-directed signal to any thread that does not block it. A helper thread that took
    the stop signal would leave the handler waiting until the main thread's blocking read of
    NextDocument returned, for up to ``--document-timeout`` (#210). A new thread inherits the
    signal mask of the thread that starts it, which gets its own mask back afterwards.
    """
    with StopSignals():
        thread.start()


@dataclass(frozen=True)
class JobInfo:
    uri: str
    state: str
    images_completed: int


@dataclass(frozen=True)
class ScannerStatus:
    state: str
    adf_state: str
    jobs: tuple[JobInfo, ...]


def parse_status(data: bytes) -> ScannerStatus:
    try:
        text = data.decode("utf-8")
        if "\x00" in text or re.search(r"<!\s*(DOCTYPE|ENTITY)", text, re.I):
            raise ValueError
        root = ET.fromstring(text)
        if root.tag != f"{{{SCAN}}}ScannerStatus":
            raise ValueError

        def required(node, tag):
            matches = node.findall(tag, NS)
            if len(matches) != 1 or not matches[0].text or not matches[0].text.strip():
                raise ValueError
            return matches[0].text.strip()

        jobs = []
        for node in root.findall("scan:Jobs/scan:JobInfo", NS):
            count = required(node, "pwg:ImagesCompleted")
            if not re.fullmatch(r"[0-9]+", count):
                raise ValueError
            jobs.append(
                JobInfo(required(node, "pwg:JobUri"), required(node, "pwg:JobState"), int(count))
            )
        return ScannerStatus(
            required(root, "pwg:State"), required(root, "scan:AdfState"), tuple(jobs)
        )
    except (UnicodeError, ET.ParseError, ValueError):
        raise ProtocolError("Invalid ScannerStatus XML.") from None


@dataclass(frozen=True)
class ScanRegion:
    """One scan region in 1/300 inch (``escl:ThreeHundredthsOfInches``).

    The unit does not depend on the requested resolution: A4 is 2480 × 3508 at 100, 300, or
    600 dpi alike. Construction validates, so an invalid region never reaches a device job.
    """

    width: int
    height: int
    x_offset: int = 0
    y_offset: int = 0

    def __post_init__(self) -> None:
        values = (self.width, self.height, self.x_offset, self.y_offset)
        if any(type(value) is not int for value in values):
            raise CaptureError("Scan region values must be integers in 1/300 inch.")
        if self.width <= 0 or self.height <= 0:
            raise CaptureError("Scan region width and height must be positive.")
        if self.x_offset < 0 or self.y_offset < 0:
            raise CaptureError("Scan region offsets must not be negative.")
        if self.x_offset + self.width > MAX_REGION_WIDTH:
            raise CaptureError(f"Scan region exceeds {MAX_REGION_WIDTH} (1/300 in) in width.")
        if self.y_offset + self.height > MAX_REGION_HEIGHT:
            raise CaptureError(f"Scan region exceeds {MAX_REGION_HEIGHT} (1/300 in) in height.")


A4_REGION = ScanRegion(width=2480, height=3508)
REGION_PRESETS = {"a4": A4_REGION}


def parse_region(text: str) -> ScanRegion:
    """``a4`` or ``WIDTHxHEIGHT[+XOFFSET+YOFFSET]`` in 1/300 inch."""
    preset = REGION_PRESETS.get(text.strip().lower())
    if preset is not None:
        return preset
    match = re.fullmatch(r"([0-9]{1,6})x([0-9]{1,6})(?:\+([0-9]{1,6})\+([0-9]{1,6}))?", text)
    if not match:
        raise CaptureError("Scan region must be a4 or WIDTHxHEIGHT[+X+Y] in 1/300 inch.")
    width, height, x_offset, y_offset = (int(group or 0) for group in match.groups())
    return ScanRegion(width=width, height=height, x_offset=x_offset, y_offset=y_offset)


def scan_settings(
    duplex: bool, resolution: int, color: str, *, region: ScanRegion = A4_REGION
) -> bytes:
    """The ScanSettings body: feeder, PDF, and always one explicit ``pwg:ScanRegion``.

    Without a region the Dev device scans its maximum feeder length (8.5 × 15.5 in, #131). The
    element names follow the PWG semantic model and the eSCL reference client sane-airscan
    (``pwg:ScanRegions/pwg:ScanRegion``). Prefixes are fixed and ``escl`` is declared so the
    ``ContentRegionUnits`` keyword is a resolvable QName.
    """
    colors = {"grayscale": "Grayscale8", "rgb": "RGB24", "bw": "BlackAndWhite1"}
    if resolution not in {100, 200, 300, 600} or color not in colors:
        raise CaptureError("Unsupported scan resolution or color.")
    if not isinstance(region, ScanRegion):
        raise CaptureError("Scan region must be a ScanRegion.")

    def element(name: str, value: str | int) -> str:
        return f"<{name}>{escape(str(value))}</{name}>"

    parts = [
        "<?xml version='1.0' encoding='utf-8'?>\n",
        f'<scan:ScanSettings xmlns:scan="{SCAN}" xmlns:pwg="{PWG}" xmlns:escl="{ESCL}">',
        element("pwg:Version", "2.0"),
        "<pwg:ScanRegions><pwg:ScanRegion>",
        element("pwg:ContentRegionUnits", REGION_UNITS),
        element("pwg:XOffset", region.x_offset),
        element("pwg:YOffset", region.y_offset),
        element("pwg:Width", region.width),
        element("pwg:Height", region.height),
        "</pwg:ScanRegion></pwg:ScanRegions>",
        element("pwg:InputSource", "Feeder"),
        element("scan:Duplex", str(duplex).lower()),
        element("scan:XResolution", resolution),
        element("scan:YResolution", resolution),
        element("scan:ColorMode", colors[color]),
        element("pwg:DocumentFormat", "application/pdf"),
        element("scan:DocumentFormatExt", "application/pdf"),
        "</scan:ScanSettings>",
    ]
    return "".join(parts).encode("utf-8")


class _Body:
    """The response as seen by the caller: body read failures are transport errors."""

    def __init__(self, response: http.client.HTTPResponse):
        self._response = response

    def __getattr__(self, name):
        return getattr(self._response, name)

    def read(self, amt: int | None = None) -> bytes:
        try:
            return self._response.read(amt)
        except (OSError, http.client.HTTPException) as exc:
            raise ProtocolError(f"HTTPS request failed: {type(exc).__name__}.") from None


class Client:
    def __init__(
        self,
        url: str,
        pin: str,
        *,
        timeout: float = 10,
        document_timeout: float = 300,
        max_attempts: int = 4,
        retry_cap: float = 2,
    ):
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or parsed.path not in {"", "/", "/eSCL", "/eSCL/"}
        ):
            raise CaptureError("Device URL must be an HTTPS device origin or /eSCL/ URL.")
        try:
            self.port = parsed.port or 443
        except ValueError:
            raise CaptureError("Invalid device port.") from None
        self.host = parsed.hostname
        host = f"[{self.host}]" if ":" in self.host else self.host
        self.authority = f"{host}:{self.port}"
        self.origin = "https://" + self.authority
        self.base_url = self.origin + (parsed.path.rstrip("/") + "/")
        self.pin = pin.replace(":", "").lower()
        if not re.fullmatch("[0-9a-f]{64}", self.pin):
            raise CaptureError("Certificate pin must contain 64 hexadecimal digits.")
        if any(not math.isfinite(v) or v <= 0 for v in (timeout, document_timeout, retry_cap)):
            raise CaptureError("Timeouts and retry cap must be finite and positive.")
        if not 1 <= max_attempts <= 100:
            raise CaptureError("Max attempts must be between 1 and 100.")
        self.timeout, self.document_timeout = timeout, document_timeout
        self.max_attempts, self.retry_cap = max_attempts, retry_cap
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self.context.check_hostname = False
        self.context.verify_mode = ssl.CERT_NONE
        self.context.minimum_version = ssl.TLSVersion.TLSv1_2

    def job_path(self, location: str) -> str:
        try:
            # Check before urljoin: it normalizes away literal traversal segments.
            path = urlsplit(location).path
            target = urlsplit(urljoin(self.base_url, location))
            port = target.port or 443
        except Interrupted:  # a ValueError too, as every CaptureError
            raise
        except ValueError:
            raise ProtocolError("Invalid job URL.") from None
        if (
            "%" in path
            or any(part in {".", ".."} for part in path.split("/"))
            or target.scheme != "https"
            or target.hostname != self.host
            or port != self.port
            or target.username
            or target.password
            or target.query
            or target.fragment
            or not re.fullmatch(r"/eSCL/ScanJobs/[A-Za-z0-9._~-]+/?", target.path)
        ):
            raise ProtocolError("Unsafe job Location or JobUri.")
        return target.path.rstrip("/")

    @contextmanager
    def request(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        *,
        document=False,
        sent: threading.Event | None = None,
        waiting=nullcontext,
    ):
        """``sent`` is set while the device may have acted on a request without a known answer.

        ``waiting`` encloses the pause before another attempt.
        """
        sent = threading.Event() if sent is None else sent
        timeout = self.document_timeout if document else self.timeout
        for attempt in range(self.max_attempts):
            connection = http.client.HTTPSConnection(
                self.host, self.port, timeout=timeout, context=self.context
            )
            timer = None
            response = None
            entered = False
            expired = threading.Event()
            started = time.monotonic()
            try:
                connection.connect()
                peer = connection.sock

                def expire(expired=expired, peer=peer):
                    expired.set()
                    try:
                        peer.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass

                timer = threading.Timer(max(0, timeout - (time.monotonic() - started)), expire)
                timer.daemon = True
                start_helper_thread(timer)
                certificate = connection.sock.getpeercert(binary_form=True)
                if not hmac.compare_digest(hashlib.sha256(certificate).hexdigest(), self.pin):
                    raise ProtocolError("Device certificate pin mismatch.")
                # connect() and pin verification precede *all* HTTP bytes.
                sent.set()
                connection.request(
                    method,
                    path,
                    body=body,
                    headers={"Host": self.authority, "Content-Type": "text/xml; charset=utf-8"},
                )
                response = connection.getresponse()
                if response.status == 503:
                    sent.clear()
                    if attempt + 1 == self.max_attempts:
                        raise ProtocolError("503 retry attempts exhausted.")
                    delay = _retry_after(response.getheader("Retry-After", "0.1"))
                    if not math.isfinite(delay):
                        delay = self.retry_cap
                    delay = min(self.retry_cap, max(0, delay))
                    timer.cancel()
                    timer.join()
                    response.close()
                    connection.close()
                    with waiting():
                        time.sleep(delay)
                    continue
                # Only failures before this point are transport errors. The caller's own
                # exceptions (e.g. ENOSPC while writing a download) propagate unchanged;
                # failures reading the body are translated by _Body.
                entered = True
                yield _Body(response)
                if expired.is_set():
                    raise ProtocolError("HTTPS request deadline exceeded.")
                return
            except (OSError, http.client.HTTPException) as exc:
                if entered:
                    raise
                raise ProtocolError(f"HTTPS request failed: {type(exc).__name__}.") from None
            finally:
                if timer is not None and timer.ident is not None:
                    timer.cancel()
                    timer.join()
                if response is not None:
                    response.close()
                connection.close()

    def status(self) -> ScannerStatus:
        with self.request("GET", "/eSCL/ScannerStatus") as response:
            if response.status != 200:
                raise ProtocolError(f"ScannerStatus returned HTTP {response.status}.")
            data = response.read(XML_LIMIT + 1)
            if len(data) > XML_LIMIT:
                raise ProtocolError("ScannerStatus XML exceeds size limit.")
            return parse_status(data)

    def create(self, settings: bytes, waiting=nullcontext) -> str:
        """The validated job path; without one no DELETE can be sent safely.

        A failure after the device may have accepted the job says so, because nothing here
        removes that job.
        """
        sent = threading.Event()
        job = None
        try:
            with self.request(
                "POST", "/eSCL/ScanJobs", settings, sent=sent, waiting=waiting
            ) as response:
                if response.status != 201:
                    sent.clear()  # the device answered that it created no job
                    raise ProtocolError(f"ScanJobs returned HTTP {response.status}.")
                location = response.getheader("Location")
                if not location:
                    raise ProtocolError("ScanJobs omitted Location.")
                job = self.job_path(location)
        except (ProtocolError, OSError) as error:
            if job is None or isinstance(error, Interrupted):
                if sent.is_set():
                    raise ProtocolError(f"{error} {JOB_MAY_REMAIN}") from None
                raise
            # The answer was complete and names the job. How its connection ended (the deadline,
            # an error while closing) does not matter: the job is usable and gets its DELETE.
        return job

    def delete(self, job: str) -> None:
        with self.request("DELETE", job) as response:
            if response.status not in {200, 202, 204, 404}:
                raise ProtocolError(f"DELETE returned HTTP {response.status}.")
