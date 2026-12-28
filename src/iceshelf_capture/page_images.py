"""Parent-side page-image API: verify opaque PNG bytes without decoding images."""

import base64
import binascii
import math
from dataclasses import dataclass
from pathlib import Path

from iceshelf_capture import limits
from iceshelf_capture.errors import IsolationError
from iceshelf_capture.geometry import RasterGeometry, expected_size, pixel_to_point
from iceshelf_capture.limits import IsolationMode
from iceshelf_capture.pdf_io import _snapshot
from iceshelf_capture.publication import sha256
from iceshelf_capture.worker_protocol import (
    MAX_PNG_BASE64,
    MAX_PNG_BYTES,
    PageImage,
    PageImageRequest,
    WorkerRequest,
    WorkerSuccess,
)
from iceshelf_capture.worker_runner import run_worker, staged_job


@dataclass(frozen=True)
class RenderedPageImage:
    source_sha256: str
    page_number: int
    geometry: RasterGeometry
    width_px: int
    height_px: int
    scale: float
    color: bool
    png_sha256: str
    png: bytes


def _verify(result: PageImage, digest: str, parameters: PageImageRequest) -> bytes:
    geometry = result.geometry
    values = (*geometry.media_box, *geometry.crop_box, geometry.dpi, result.scale)
    if (
        result.source_sha256 != digest
        or result.page_number != parameters.page_number
        or result.color != parameters.color
        or geometry.dpi != parameters.dpi
        or any(not math.isfinite(value) for value in values)
        or not 0 < result.scale <= 1
        or not 0 < min(result.width_px, result.height_px)
        or max(result.width_px, result.height_px) > parameters.longest_edge
        or len(result.png) > MAX_PNG_BASE64
    ):
        raise IsolationError("WORKER_PROTOCOL")
    try:
        size = expected_size(geometry.crop_box, geometry.rotation_clockwise, geometry.dpi)
        if size != (geometry.width_px, geometry.height_px) or min(size) <= 0:
            raise ValueError
        scale = min(1.0, parameters.longest_edge / max(size))
        if result.scale != scale or any(
            abs(actual - rendered * result.scale) > 1
            for actual, rendered in zip((result.width_px, result.height_px), size, strict=True)
        ):
            raise ValueError
        png = base64.b64decode(result.png, validate=True)
    except (ValueError, OverflowError, binascii.Error):
        raise IsolationError("WORKER_PROTOCOL") from None
    if (
        len(png) > MAX_PNG_BYTES
        or not png.startswith(b"\x89PNG\r\n\x1a\n")
        or sha256(png) != result.png_sha256
    ):
        raise IsolationError("WORKER_PROTOCOL")
    return png


def render_page_image(
    path: Path,
    page_number: int,
    *,
    dpi: float,
    longest_edge: int,
    color: bool = False,
    isolation: IsolationMode | None = None,
) -> RenderedPageImage:
    """Render a snapshot in one isolated worker; never parse its PNG in the parent."""
    parameters = PageImageRequest(
        page_number=page_number, dpi=dpi, longest_edge=longest_edge, color=color
    )
    mode = limits.DEFAULT_MODE if isolation is None else isolation
    data = _snapshot(path)
    with staged_job(data) as (source, _):
        response = run_worker(
            WorkerRequest(
                operation="render_page_image", input_path=str(source), page_image=parameters
            ),
            mode=mode,
            limits=limits.DEFAULT_LIMITS,
        )
    if not isinstance(response, WorkerSuccess) or not isinstance(response.result, PageImage):
        raise IsolationError("WORKER_PROTOCOL")
    result = response.result
    png = _verify(result, sha256(data), parameters)
    return RenderedPageImage(
        source_sha256=result.source_sha256,
        page_number=result.page_number,
        geometry=result.geometry,
        width_px=result.width_px,
        height_px=result.height_px,
        scale=result.scale,
        color=result.color,
        png_sha256=result.png_sha256,
        png=png,
    )


def image_to_page_points(image: RenderedPageImage, x: float, y: float) -> tuple[float, float]:
    """Map displayed PNG pixel coordinates to unrotated ``page-points/1``.

    Coordinates are continuous edge positions (0 is the left image edge, ``width_px`` the
    right edge), as model boxes are; pixel centers would need ``(x + 0.5) / scale - 0.5``.
    The resized PNG rounds each axis separately and clamps it to at least one pixel
    (#104), so the full-size raster coordinate is recovered with the per-axis ratio of
    the rendered size to the PNG size, not with the nominal ``scale``.
    """
    if not all(math.isfinite(value) for value in (x, y)):
        raise ValueError("Image coordinates must be finite.")
    geometry = image.geometry
    return pixel_to_point(
        geometry,
        x * geometry.width_px / image.width_px,
        y * geometry.height_px / image.height_px,
    )


def normalized_to_page_points(
    image: RenderedPageImage, x: float, y: float, base: float = 1000
) -> tuple[float, float]:
    """Map model coordinates in [0, base] to ``page-points/1``."""
    if not math.isfinite(base) or base <= 0 or not (0 <= x <= base and 0 <= y <= base):
        raise ValueError("Normalized coordinates must be within a finite positive base.")
    return image_to_page_points(image, x * image.width_px / base, y * image.height_px / base)
