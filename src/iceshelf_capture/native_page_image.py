"""Child-only bounded page-image rendering; import only after limits and seccomp."""

import base64
import io
from pathlib import Path

import pypdfium2 as pdfium
from PIL import Image

from iceshelf_capture.errors import CaptureError, IsolationError
from iceshelf_capture.native_raster import (
    RasterBudget,
    open_document,
    render_page,
    resolve_boxes,
)
from iceshelf_capture.pdf_io import _snapshot
from iceshelf_capture.publication import sha256
from iceshelf_capture.worker_protocol import (
    MAX_PNG_BASE64,
    MAX_PNG_BYTES,
    PageImage,
    WorkerRequest,
)


def render(request: WorkerRequest) -> PageImage:
    parameters = request.page_image
    assert parameters is not None
    data = _snapshot(Path(request.input_path))
    try:
        document = open_document(data)
    except pdfium.PdfiumError:
        raise CaptureError("The PDF was rejected by the renderer.") from None
    try:
        number = parameters.page_number
        image, geometry = render_page(
            document,
            number,
            parameters.dpi,
            RasterBudget(),
            boxes=resolve_boxes(data, (number,))[number],
            color=parameters.color,
        )
    finally:
        document.close()
    scale = min(1.0, parameters.longest_edge / max(image.size))
    try:
        if scale < 1:
            resized = image.resize(
                tuple(max(1, round(side * scale)) for side in image.size), Image.Resampling.LANCZOS
            )
            image.close()
            image = resized
        if parameters.color and image.mode != "RGB":
            converted = image.convert("RGB")
            image.close()
            image = converted
        stream = io.BytesIO()
        image.save(stream, format="PNG", optimize=False, compress_level=9)
        png = stream.getvalue()
        if len(png) > MAX_PNG_BYTES:
            raise IsolationError("RESOURCE_LIMIT")
        encoded = base64.b64encode(png).decode("ascii")
        if len(encoded) > MAX_PNG_BASE64:
            raise IsolationError("RESOURCE_LIMIT")
        return PageImage(
            source_sha256=sha256(data),
            page_number=parameters.page_number,
            geometry=geometry,
            width_px=image.width,
            height_px=image.height,
            scale=scale,
            color=parameters.color,
            png_sha256=sha256(png),
            png=encoded,
        )
    finally:
        image.close()
