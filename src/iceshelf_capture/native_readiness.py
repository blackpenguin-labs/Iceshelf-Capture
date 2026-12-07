"""Child-only readiness probe (#25). Never import this module in the parent process.

It runs after the worker's resource limits and seccomp filter. It reads what the process can
observe about its own confinement, then loads every engine and uses it on the job: QPDF opens
the staged input, PDFium renders its page, zxing-cpp scans an image made here, and Tesseract
initializes with the requested languages. An installed binding must lie in the range this
package declares; that is the existing requirement, not a new policy. Only booleans, fixed
reasons, and engine identities leave the worker.
"""

import ctypes
from importlib.metadata import PackageNotFoundError, requires, version
from pathlib import Path

from iceshelf_capture.errors import CaptureError
from iceshelf_capture.models_observation import Engine
from iceshelf_capture.models_readiness import (
    EngineCheck,
    EngineReason,
    IsolationFacts,
    ReadinessProbe,
)
from iceshelf_capture.ocr_data import MISSING_LANGUAGE, language_data
from iceshelf_capture.worker_protocol import WorkerRequest

PACKAGE = "iceshelf-capture"
# The measured PDFium binaries of docs/compatibility.md: the builds shipped by the admitted
# pypdfium2 wheels, without feature flags. Another origin or a V8/XFA build is unmeasured.
SUPPORTED_ORIGINS = frozenset({"pdfium-binaries", "sourcebuild-toolchained"})
# The job's page is 72 x 72 pt with a dark square in its middle: 72 x 72 pixels at scale 1.
SIDE = 72
SQUARE = (18, 18, 53, 53)
HOST_UID_MAP = [(0, 0, 4294967295)]

Outcome = tuple[EngineReason | None, list[Engine]]


def _observed(read) -> bool:
    try:
        return bool(read())
    except (OSError, ValueError, KeyError):
        return False


def isolation_facts() -> IsolationFacts:
    """Observations of this process; the parent decides whether they prove strict isolation."""
    try:
        lines = Path("/proc/self/status").read_text().splitlines()
        status = {key: value.strip() for key, _, value in (line.partition(":") for line in lines)}
    except OSError:
        status = {}

    def capabilities_dropped() -> bool:
        return all(int(status[name], 16) == 0 for name in ("CapEff", "CapPrm", "CapBnd"))

    def user_namespace() -> bool:
        lines = Path("/proc/self/uid_map").read_text().splitlines()
        mapping = [tuple(int(part) for part in line.split()) for line in lines]
        return bool(mapping) and mapping != HOST_UID_MAP

    def loopback_only() -> bool:
        lines = Path("/proc/net/dev").read_text().splitlines()[2:]
        return [line.partition(":")[0].strip() for line in lines] == ["lo"]

    return IsolationFacts(
        seccomp_filter=status.get("Seccomp") == "2",
        no_new_privileges=status.get("NoNewPrivs") == "1",
        capabilities_dropped=_observed(capabilities_dropped),
        user_namespace=_observed(user_namespace),
        network_isolated=_observed(loopback_only),
    )


def _declared() -> dict:
    """The specifier of every unconditional dependency this package declares."""
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name

    declared = {}
    for entry in requires(PACKAGE) or ():
        requirement = Requirement(entry)
        if requirement.marker is None:
            declared[canonicalize_name(requirement.name)] = requirement.specifier
    return declared


def _in_range(declared: dict, distribution: str) -> bool:
    from packaging.version import InvalidVersion, Version

    try:
        installed = Version(version(distribution))
        return declared[distribution].contains(installed, prereleases=True)
    except (KeyError, PackageNotFoundError, InvalidVersion):
        return False


def _identity(name: str, read) -> list[Engine]:
    """An engine identity, or none when its version cannot be read or represented."""
    try:
        return [Engine(name=name, version=read())]
    except Exception:
        return []


def _first(*reasons: EngineReason | None) -> EngineReason | None:
    return next((reason for reason in reasons if reason is not None), None)


def _pdfium(data: bytes, declared: dict) -> Outcome:
    try:
        import pypdfium2 as pdfium

        from iceshelf_capture.native_raster import pdfium_engine
    except Exception:
        return "engine_unavailable", []
    identities = _identity("pypdfium2", lambda: version("pypdfium2"))
    try:
        info = pdfium.version.PDFIUM_INFO
        identities.insert(0, pdfium_engine())
        supported = info.origin in SUPPORTED_ORIGINS and not info.flags
    except Exception:
        supported = False
    try:
        document = pdfium.PdfDocument(data)
        try:
            pages = len(document)
            image = document[0].render(scale=1).to_pil().convert("L")
        finally:
            document.close()
        middle = SIDE // 2
        rendered = (
            pages == 1
            and image.size == (SIDE, SIDE)
            and image.getpixel((middle, middle)) < 64
            and image.getpixel((4, 4)) > 192
        )
    except Exception:
        rendered = False
    return _first(
        None if _in_range(declared, "pypdfium2") else "version_unsupported",
        None if supported else "build_unsupported",
        None if rendered else "engine_failed",
    ), identities


def _qpdf(path: Path, declared: dict) -> Outcome:
    try:
        import pikepdf
    except Exception:
        return "engine_unavailable", []
    identities = [
        *_identity("pikepdf", lambda: pikepdf.__version__),
        *_identity("qpdf", lambda: pikepdf.__libqpdf_version__),
    ]
    try:
        with pikepdf.open(path) as pdf:
            opened = len(pdf.pages) == 1
    except Exception:
        opened = False
    return _first(
        None if _in_range(declared, "pikepdf") else "version_unsupported",
        None if opened else "engine_failed",
    ), identities


def _zxing(declared: dict) -> Outcome:
    try:
        import zxingcpp
        from PIL import Image, ImageDraw
    except Exception:
        return "engine_unavailable", []
    identities = _identity("zxing-cpp", lambda: version("zxing-cpp"))
    try:
        image = Image.new("L", (SIDE, SIDE), 255)
        ImageDraw.Draw(image).rectangle(SQUARE, fill=0)
        scanned = isinstance(zxingcpp.read_barcodes(image), list)
    except Exception:
        scanned = False
    return _first(
        None if _in_range(declared, "zxing-cpp") else "version_unsupported",
        None if scanned else "engine_failed",
    ), identities


def _present(language: str) -> bool:
    try:
        language_data((language,))
    except (CaptureError, OSError):
        return False
    return True


def _tesseract(languages: tuple[str, ...]) -> tuple[EngineReason | None, tuple[bool, ...], list]:
    if not languages:
        return "not_requested", (), []
    present = tuple(_present(language) for language in languages)
    try:
        ctypes.CDLL("libtesseract.so.5")
        from iceshelf_capture.native_tesseract import Tesseract
    except Exception:
        return "engine_unavailable", present, []
    if not all(present):
        return "tessdata_missing", present, []
    try:
        engine = Tesseract(languages)
    except CaptureError as error:
        reason = "tessdata_missing" if str(error) == MISSING_LANGUAGE else "engine_failed"
        return reason, present, []
    except Exception:
        return "engine_failed", present, []
    try:
        return None, present, [engine.engine]
    finally:
        engine.close()


def probe(request: WorkerRequest) -> ReadinessProbe:
    facts = isolation_facts()
    try:
        declared = _declared()
    except Exception:
        declared = {}  # Unreadable metadata: no binding can be shown to be in range.
    path = Path(request.input_path)
    try:
        data = path.read_bytes()
    except OSError:
        data = b""
    outcomes = {
        "pdfium": _pdfium(data, declared),
        "qpdf": _qpdf(path, declared),
        "zxing": _zxing(declared),
    }
    tesseract, tessdata, ocr = _tesseract(request.ocr_languages)
    return ReadinessProbe(
        isolation=facts,
        engines=(
            *(EngineCheck(check=name, reason=reason) for name, (reason, _) in outcomes.items()),
            EngineCheck(check="tesseract", reason=tesseract),
        ),
        tessdata=tessdata,
        identities=(*(engine for _, found in outcomes.values() for engine in found), *ocr),
    )
