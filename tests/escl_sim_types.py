"""Core types, models, TLS helpers, and synthetic document fixtures for eSCL simulation."""

from __future__ import annotations

import hashlib
import io
import ssl
import subprocess
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

import pikepdf
from PIL import Image

# eSCL XML namespaces
SCAN_NS = "http://schemas.hp.com/imaging/escl/2011/05/03"
PWG_NS = "http://www.pwg.org/schemas/2010/12/sm"


@dataclass(frozen=True)
class TlsMaterial:
    """Self-signed TLS certificate and private key for local eSCL simulation."""

    cert_path: Path
    key_path: Path
    fingerprint_sha256: str


def make_tls_material(directory: Path) -> TlsMaterial:
    """Generate self-signed EC key and certificate for 127.0.0.1 via openssl CLI."""
    directory.mkdir(parents=True, exist_ok=True)
    key_path = directory / "server.key"
    cert_path = directory / "server.crt"

    cmd = [
        "openssl",
        "req",
        "-x509",
        "-newkey",
        "ec",
        "-pkeyopt",
        "ec_paramgen_curve:prime256v1",
        "-nodes",
        "-keyout",
        str(key_path),
        "-out",
        str(cert_path),
        "-days",
        "1",
        "-subj",
        "/CN=127.0.0.1",
        "-addext",
        "subjectAltName=IP:127.0.0.1",
    ]
    subprocess.run(cmd, capture_output=True, text=True, check=True)

    der = ssl.PEM_cert_to_DER_cert(cert_path.read_text(encoding="utf-8"))
    fingerprint = hashlib.sha256(der).hexdigest().lower()

    return TlsMaterial(
        cert_path=cert_path,
        key_path=key_path,
        fingerprint_sha256=fingerprint,
    )


def synthetic_pdf(pages: int = 1) -> bytes:
    """Return a valid PDF with N blank A4 pages built with pikepdf."""
    pdf = pikepdf.new()
    # Standard A4 dimensions in points: 210mm x 297mm -> 595.28 x 841.89 pt
    for _ in range(max(1, pages)):
        pdf.add_blank_page(page_size=(595.28, 841.89))
    buf = io.BytesIO()
    pdf.save(buf)
    return buf.getvalue()


def labeled_duplex_pdf(pages: list[tuple[str | None, tuple[float, float]]]) -> bytes:
    """Return a deterministic PDF whose pages carry optional labels and explicit sizes in pt."""
    with pikepdf.Pdf.new() as pdf:
        font = pdf.make_indirect(
            pikepdf.Dictionary(
                Type=pikepdf.Name.Font,
                Subtype=pikepdf.Name.Type1,
                BaseFont=pikepdf.Name.Helvetica,
            )
        )
        for label, (width_pt, height_pt) in pages:
            page = pdf.add_blank_page(page_size=(width_pt, height_pt))
            if label is not None:
                escaped = label.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
                page.obj.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))
                text_y = max(24.0, height_pt - 60.0)
                stream = f"BT /F1 18 Tf 36 {text_y:.2f} Td ({escaped}) Tj ET\n"
                page.obj.Contents = pdf.make_stream(stream.encode("ascii"))
        buf = io.BytesIO()
        pdf.save(buf, deterministic_id=True)
        return buf.getvalue()


def minimal_jpeg() -> bytes:
    """Return a valid synthetic 16x16 JPEG payload for unsupported-format tests."""
    buf = io.BytesIO()
    Image.new("RGB", (16, 16), color=(240, 240, 240)).save(buf, format="JPEG")
    return buf.getvalue()


@dataclass(frozen=True)
class ScanSettings:
    """Parsed eSCL ScanSettings POST body."""

    input_source: str | None = None
    duplex: bool | None = None
    x_resolution: int | None = None
    y_resolution: int | None = None
    color_mode: str | None = None
    document_format: str | None = None
    document_format_ext: str | None = None
    raw_xml: str = ""
    # ``(width, height, x_offset, y_offset)`` from exactly one pwg:ScanRegions/pwg:ScanRegion in
    # 1/300 inch, or None when the request carries no (well-formed) region.
    region: tuple[int, int, int, int] | None = None


def parse_scan_settings(body: bytes) -> ScanSettings:
    """Extract scan settings from an eSCL ScanSettings XML payload."""
    if not body.strip():
        return ScanSettings()
    raw_str = body.decode("utf-8", errors="replace")
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        return ScanSettings(raw_xml=raw_str)

    def find_text(tag: str) -> str | None:
        for elem in root.iter():
            local = elem.tag.split("}")[-1] if "}" in elem.tag else elem.tag
            if local.lower() == tag.lower():
                return elem.text.strip() if elem.text else ""
        return None

    input_source = find_text("InputSource")
    duplex_raw = find_text("Duplex")
    duplex = duplex_raw.lower() in ("true", "1", "yes", "on") if duplex_raw is not None else None

    x_raw = find_text("XResolution")
    y_raw = find_text("YResolution")
    x_res = int(x_raw) if x_raw and x_raw.isdigit() else None
    y_res = int(y_raw) if y_raw and y_raw.isdigit() else None

    return ScanSettings(
        region=_region(root),
        input_source=input_source,
        duplex=duplex,
        x_resolution=x_res,
        y_resolution=y_res,
        color_mode=find_text("ColorMode"),
        document_format=find_text("DocumentFormat"),
        document_format_ext=find_text("DocumentFormatExt"),
        raw_xml=raw_str,
    )


def _region(root: ET.Element) -> tuple[int, int, int, int] | None:
    """Honor a region only in the eSCL form: pwg namespace and 1/300 inch units."""
    containers = root.findall(f"{{{PWG_NS}}}ScanRegions")
    if len(containers) != 1:
        return None
    regions = containers[0].findall(f"{{{PWG_NS}}}ScanRegion")
    if len(regions) != 1:
        return None
    region = regions[0]
    if region.findtext(f"{{{PWG_NS}}}ContentRegionUnits") != "escl:ThreeHundredthsOfInches":
        return None
    values = []
    for name in ("Width", "Height", "XOffset", "YOffset"):
        text = region.findtext(f"{{{PWG_NS}}}{name}")
        if text is None or not text.isdigit():
            return None
        values.append(int(text))
    return tuple(values)  # type: ignore[return-value]


# The Dev device without a region: its maximum feeder length, 8.5 x 15.5 in (#131).
FEEDER_MAX_REGION = (2550, 4650, 0, 0)


def sheet_pdf(settings: ScanSettings | None, pages: int = 1) -> bytes:
    """A scanned-looking PDF whose geometry follows the requested region like the device.

    Each page holds one grayscale image at the requested resolution; the MediaBox is the region
    size in points. Without a region the device returns its maximum feeder length.
    """
    width, height, _x, _y = (settings and settings.region) or FEEDER_MAX_REGION
    resolution = (settings and settings.x_resolution) or 300
    pixels_w = round(width * resolution / 300)
    pixels_h = round(height * resolution / 300)
    pdf = pikepdf.new()
    for _ in range(max(1, pages)):
        image = pikepdf.Stream(pdf, b"\xff" * (pixels_w * pixels_h))
        image.Type, image.Subtype = pikepdf.Name.XObject, pikepdf.Name.Image
        image.Width, image.Height = pixels_w, pixels_h
        image.ColorSpace, image.BitsPerComponent = pikepdf.Name.DeviceGray, 8
        page_w, page_h = width * 72 / 300, height * 72 / 300
        content = pikepdf.Stream(pdf, f"q {page_w:.4f} 0 0 {page_h:.4f} 0 0 cm /Im0 Do Q".encode())
        page = pikepdf.Dictionary(
            Type=pikepdf.Name.Page,
            MediaBox=[0, 0, page_w, page_h],
            Resources=pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im0=image)),
            Contents=content,
        )
        pdf.pages.append(pikepdf.Page(page))
    buf = io.BytesIO()
    pdf.save(buf, compress_streams=True)
    return buf.getvalue()


class NextDocumentResponse:
    """Base marker class for NextDocument responses."""


@dataclass
class SheetResponse(NextDocumentResponse):
    """Serve a PDF rendered from the job's ScanSettings (region and resolution)."""

    pages: int = 1


@dataclass
class DocumentResponse(NextDocumentResponse):
    """Serve a complete document with optional delay and custom headers."""

    data: bytes
    delay: float = 0.0
    content_type: str = "application/pdf"
    headers: dict[str, str] | None = None


@dataclass
class StatusResponse(NextDocumentResponse):
    """Serve an HTTP status code (e.g. 503 Retry-After, 404)."""

    status: int = 404
    delay: float = 0.0
    headers: dict[str, str] | None = None
    body: bytes = b""


@dataclass
class StreamingResponse(NextDocumentResponse):
    """Stream N bytes in fixed chunks without holding the entire payload in RAM."""

    total_bytes: int
    chunk_size: int = 65536
    content_type: str = "application/pdf"
    delay: float = 0.0
    headers: dict[str, str] | None = None


@dataclass
class TruncatedResponse(NextDocumentResponse):
    """Serve an intentionally partial HTTP response and close the connection early."""

    data: bytes
    declared_length: int | None = None
    chunked: bool = False
    content_type: str = "application/pdf"
    delay: float = 0.0


@dataclass(frozen=True)
class TimelineStep:
    """One step in the ScannerStatus timeline during an active job."""

    job_state: str  # Processing, Completed, Canceled, Aborted
    images_completed: int = 0
    adf_state: str = "ScannerAdfProcessing"
    job_state_reasons: list[str] | None = None
    pwg_state: str = "Processing"
    at_seconds: float = 0.0
    after_documents: int | None = None
    after_polls: int | None = None


@dataclass
class Scenario:
    """Configuration describing scanner state and sequence for one scan job."""

    initial_pwg_state: str = "Idle"
    initial_adf_state: str = "ScannerAdfLoaded"
    create_job_status: int = 201
    create_job_headers: dict[str, str] | None = None
    timeline: list[TimelineStep] = field(default_factory=list)
    next_documents: list[NextDocumentResponse] = field(default_factory=list)
    delete_status: int = 404
    advance_on_poll: bool = False
    malformed_scanner_status_xml: bool = False
    malformed_capabilities_xml: bool = False
    status_responses: list[StatusResponse] = field(default_factory=list)
    create_job_location: str | None = None
    omit_create_location: bool = False
    duplicate_job_info: bool = False
    swap_tls_after_create: TlsMaterial | None = None
