"""Synthetic isolated page images, opaque-byte validation and coordinate binding."""

import base64
import io
import subprocess
import sys
from dataclasses import FrozenInstanceError
from hashlib import sha256

import pikepdf
import pytest
from PIL import Image
from pydantic import ValidationError

from iceshelf_capture import page_images
from iceshelf_capture.errors import IsolationError
from iceshelf_capture.geometry import MAX_SINGLE, pixel_to_point, point_to_pixel
from iceshelf_capture.page_images import (
    image_to_page_points,
    normalized_to_page_points,
    render_page_image,
)
from iceshelf_capture.worker_protocol import (
    MAX_PNG_BASE64,
    MAX_PNG_BYTES,
    PageImage,
    PageImageRequest,
    WorkerRequest,
    WorkerSuccess,
    response_adapter,
)


@pytest.fixture
def marked_pdf(tmp_path):
    def make(rotation=0):
        path = tmp_path / f"marked-{rotation}.pdf"
        with pikepdf.Pdf.new() as pdf:
            for color in ("0 0 0", "1 0 0"):
                page = pdf.add_blank_page(page_size=(400, 500))
                page.obj.CropBox = pikepdf.Array((30, 40, 370, 480))
                page.obj.Contents = pdf.make_stream(f"{color} rg 90 140 20 20 re f".encode())
                page.rotate(rotation, relative=False)
            pdf.save(path)
        return path

    return make


def render(path, page_number=1, **kwargs):
    return render_page_image(path, page_number, dpi=144, longest_edge=256, **kwargs)


def test_source_page_color_and_determinism(marked_pdf):
    path = marked_pdf()
    gray = render(path)
    repeated = render(path)
    rgb = render(path, 2, color=True)
    assert gray.source_sha256 == sha256(path.read_bytes()).hexdigest()
    assert (gray.page_number, rgb.page_number) == (1, 2)
    assert gray.png == repeated.png
    assert gray.png_sha256 == sha256(gray.png).hexdigest()
    assert gray.png != rgb.png
    assert gray.color is False and rgb.color is True
    with Image.open(io.BytesIO(gray.png)) as decoded:
        assert decoded.mode == "L"
    with Image.open(io.BytesIO(rgb.png)) as decoded:
        assert decoded.mode == "RGB"
        assert any(
            decoded.getpixel((x, y))[0] > decoded.getpixel((x, y))[1] + 50
            for y in range(decoded.height)
            for x in range(decoded.width)
        )
    with pytest.raises(FrozenInstanceError):
        gray.scale = 2


@pytest.mark.parametrize("longest_edge", [256, 512, 4096])
def test_downscale_never_upscales(marked_pdf, longest_edge):
    image = render_page_image(marked_pdf(), 1, dpi=72, longest_edge=longest_edge)
    assert max(image.width_px, image.height_px) == min(longest_edge, 440)
    assert image.scale == min(1, longest_edge / 440)
    assert image.width_px <= image.geometry.width_px
    assert image.height_px <= image.geometry.height_px
    with Image.open(io.BytesIO(image.png)) as decoded:
        assert decoded.size == (image.width_px, image.height_px)


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
@pytest.mark.parametrize("longest_edge", [256, 4096])
def test_mark_coordinates_round_trip(marked_pdf, rotation, longest_edge):
    image = render_page_image(marked_pdf(rotation), 1, dpi=144, longest_edge=longest_edge)
    with Image.open(io.BytesIO(image.png)) as decoded:
        pixels = decoded.load()
        dark = [
            (x + 0.5, y + 0.5)
            for y in range(decoded.height)
            for x in range(decoded.width)
            if pixels[x, y] < 128
        ]
    x = sum(x for x, _ in dark) / len(dark)
    y = sum(y for _, y in dark) / len(dark)
    expected = (100, 350)
    assert image_to_page_points(image, x, y) == pytest.approx(expected, abs=1)
    assert normalized_to_page_points(
        image, x / image.width_px * 1000, y / image.height_px * 1000
    ) == pytest.approx(expected, abs=1)
    px, py = point_to_pixel(image.geometry, *expected)
    # Exact inverse: the resized PNG rounds each axis separately (#104).
    assert image_to_page_points(
        image,
        px * image.width_px / image.geometry.width_px,
        py * image.height_px / image.geometry.height_px,
    ) == pytest.approx(expected, abs=1e-9)


@pytest.fixture
def tall_marked(tmp_path):
    """A 3 x 4096 pt page (one displayed pixel wide at 256 px) with a large crop origin.

    The CropBox extends beyond the MediaBox on the right and top, so the rendered
    geometry is the visible intersection of the two (#19): 3 x 4096 pt from user
    (1001, 500) to (1004, 4596).
    """

    def make(rotation=0):
        path = tmp_path / f"tall-{rotation}.pdf"
        with pikepdf.Pdf.new() as pdf:
            page = pdf.add_blank_page(page_size=(4, 4096))
            page.obj.MediaBox = pikepdf.Array((1000.0, 500.0, 1004.0, 4596.0))
            page.obj.CropBox = pikepdf.Array((1001.0, 497.0, 1009.0, 4600.0))
            page.obj.Contents = pdf.make_stream(b"0 g 1002 5003 1 40 re f")
            page.rotate(rotation, relative=False)
            pdf.save(path)
        return path

    return make


def assert_corners_recover_raster_coordinates(image):
    """PNG corners map to exactly the raster corners of the full-size render (#104)."""
    geometry = image.geometry
    corners = (
        ((0, 0), (0, 0)),
        ((image.width_px, 0), (geometry.width_px, 0)),
        ((0, image.height_px), (0, geometry.height_px)),
        ((image.width_px, image.height_px), (geometry.width_px, geometry.height_px)),
    )
    for (x, y), (gx, gy) in corners:
        assert image_to_page_points(image, x, y) == pixel_to_point(geometry, gx, gy)
        assert normalized_to_page_points(
            image, x * 1000 / image.width_px, y * 1000 / image.height_px
        ) == pixel_to_point(geometry, gx, gy)


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_one_pixel_edge_recovers_exact_coordinates(tall_marked, rotation):
    """A clamped one-pixel edge must not stretch coordinates by the nominal scale."""
    image = render_page_image(tall_marked(rotation), 1, dpi=72, longest_edge=256)
    short, long = (1, 256) if rotation in (0, 180) else (256, 1)
    assert (image.width_px, image.height_px) == (short, long)
    assert (image.geometry.width_px, image.geometry.height_px) == (
        (3, 4096) if rotation in (0, 180) else (4096, 3)
    )
    assert image.scale == pytest.approx(0.0625)
    assert_corners_recover_raster_coordinates(image)


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_rounded_dimensions_recover_exact_coordinates(marked_pdf, rotation):
    """Rounded resized dimensions need per-axis ratios, not the nominal scale."""
    image = render_page_image(marked_pdf(rotation), 1, dpi=144, longest_edge=256)
    wide, high = (198, 256) if rotation in (0, 180) else (256, 198)
    assert (image.width_px, image.height_px) == (wide, high)
    assert_corners_recover_raster_coordinates(image)


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_interior_points_use_per_axis_ratios(marked_pdf, rotation):
    """Every interior PNG point maps through its own axis ratio into the raster."""
    image = render_page_image(marked_pdf(rotation), 1, dpi=144, longest_edge=256)
    geometry = image.geometry
    for x, y in ((1, 1), (37, 111), (image.width_px - 1, image.height_px - 3)):
        assert image_to_page_points(image, x, y) == pixel_to_point(
            geometry,
            x * geometry.width_px / image.width_px,
            y * geometry.height_px / image.height_px,
        )
        assert normalized_to_page_points(
            image, x * 1000 / image.width_px, y * 1000 / image.height_px
        ) == pixel_to_point(
            geometry,
            x * geometry.width_px / image.width_px,
            y * geometry.height_px / image.height_px,
        )


@pytest.mark.parametrize(
    "change",
    [
        {"page_number": 0},
        {"page_number": True},
        {"dpi": 0},
        {"dpi": 301},
        {"dpi": float("nan")},
        {"dpi": float("inf")},
        {"longest_edge": 255},
        {"longest_edge": 4097},
        {"longest_edge": 256.5},
        {"color": 1},
    ],
)
def test_invalid_parameters_rejected_before_runner(change, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Invalid parameters must not launch a worker.")

    monkeypatch.setattr(page_images, "run_worker", forbidden)
    values = {"page_number": 1, "dpi": 72, "longest_edge": 256, **change}
    with pytest.raises(ValidationError):
        render_page_image(None, **values)


def test_invalid_page(marked_pdf):
    with pytest.raises(IsolationError, match="INPUT_REJECTED"):
        render(marked_pdf(), 3)


def test_operation_parameters_required_and_exclusive():
    parameters = PageImageRequest(page_number=1, dpi=72, longest_edge=256)
    with pytest.raises(ValidationError):
        WorkerRequest(operation="render_page_image", input_path="unused")
    with pytest.raises(ValidationError):
        WorkerRequest(operation="inventory", input_path="unused", page_image=parameters)
    request = WorkerRequest(
        operation="render_page_image", input_path="unused", page_image=parameters
    )
    assert WorkerRequest.model_validate_json(request.model_dump_json()) == request


@pytest.mark.parametrize(
    "change",
    [
        {"png_sha256": "0" * 64},
        {"source_sha256": "0" * 64},
        {"page_number": 2},
        {"color": True},
        {"png": "!not-base64"},
        {"png": base64.b64encode(b"not PNG").decode()},
        {"png": "A" * (MAX_PNG_BASE64 + 1)},
        {"png": base64.b64encode(b"x" * (MAX_PNG_BYTES + 1)).decode()},
        {"scale": 1.1},
        {"scale": 0},
        {"scale": float("nan")},
        {"width_px": 1},
        {"height_px": 4096},
    ],
)
def test_tampered_responses_rejected(marked_pdf, monkeypatch, change):
    real_runner = page_images.run_worker

    def tamper(*args, **kwargs):
        response = real_runner(*args, **kwargs)
        assert isinstance(response.result, PageImage)
        return response.model_copy(update={"result": response.result.model_copy(update=change)})

    monkeypatch.setattr(page_images, "run_worker", tamper)
    with pytest.raises(IsolationError, match="WORKER_PROTOCOL"):
        render(marked_pdf())


def test_a_box_beyond_single_precision_is_no_page_image(marked_pdf, monkeypatch):
    real_runner = page_images.run_worker
    wide = (-MAX_SINGLE, 0.0, MAX_SINGLE, 500.0)

    def tamper(*args, **kwargs):
        response = real_runner(*args, **kwargs)
        geometry = response.result.geometry.model_copy(update={"crop_box": wide})
        result = response.result.model_copy(update={"geometry": geometry})
        return response.model_copy(update={"result": result})

    monkeypatch.setattr(page_images, "run_worker", tamper)
    with pytest.raises(IsolationError, match="WORKER_PROTOCOL"):
        render(marked_pdf())


def test_parent_import_is_model_network_and_native_free():
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-c",
            "import sys; import iceshelf_capture.page_images; "
            "assert not {'pikepdf', 'pypdfium2', 'PIL', 'requests', 'httpx', "
            "'urllib.request', 'openai', 'torch', 'transformers'} & set(sys.modules)",
        ],
        check=True,
    )


def test_render_never_decodes_in_parent(marked_pdf, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Parent must not decode PNG.")

    monkeypatch.setattr(Image, "open", forbidden)
    assert render(marked_pdf()).png.startswith(b"\x89PNG\r\n\x1a\n")


@pytest.mark.parametrize("coordinates", [(0, 0, 0), (-1, 0, 1000), (1001, 0, 1000)])
def test_invalid_normalized_coordinates(marked_pdf, coordinates):
    with pytest.raises(ValueError):
        normalized_to_page_points(render(marked_pdf()), *coordinates)


def test_child_filter_precedes_page_image_import(marked_pdf):
    code = """
import sys
from iceshelf_capture import _worker, seccomp_linux
original = _worker.apply_limits
order = []
def apply(settings):
    assert 'PIL' not in sys.modules and 'pypdfium2' not in sys.modules
    original(settings)
    order.append('limits')
def install():
    assert order == ['limits']
    assert 'iceshelf_capture.native_page_image' not in sys.modules
    assert 'PIL' not in sys.modules and 'pypdfium2' not in sys.modules
    order.append('filter')
_worker.apply_limits = apply
seccomp_linux.install_filter = install
_worker.main()
assert order == ['limits', 'filter']
assert 'iceshelf_capture.native_page_image' in sys.modules
"""
    request = WorkerRequest(
        operation="render_page_image",
        input_path=str(marked_pdf()),
        mode="strict",
        page_image=PageImageRequest(page_number=1, dpi=72, longest_edge=256),
    )
    response = subprocess.run(
        [sys.executable, "-I", "-B", "-c", code],
        input=request.model_dump_json(),
        capture_output=True,
        text=True,
        check=True,
    )
    assert isinstance(response_adapter.validate_json(response.stdout).result, PageImage)


def test_child_png_overflow_is_resource_limit(marked_pdf):
    code = """
import sys
from iceshelf_capture import _worker, native_page_image
from PIL import Image
def oversized(self, stream, **kwargs):
    stream.write(b'x' * (native_page_image.MAX_PNG_BYTES + 1))
Image.Image.save = oversized
_worker.main()
"""
    request = WorkerRequest(
        operation="render_page_image",
        input_path=str(marked_pdf()),
        mode="limits-only",
        page_image=PageImageRequest(page_number=1, dpi=72, longest_edge=256),
    )
    response = subprocess.run(
        [sys.executable, "-I", "-B", "-c", code],
        input=request.model_dump_json(),
        capture_output=True,
        text=True,
        check=True,
    )
    assert response_adapter.validate_json(response.stdout).code == "RESOURCE_LIMIT"


def test_worker_response_stays_below_cap(marked_pdf):
    image = render(marked_pdf())
    result = PageImage(
        **{key: value for key, value in vars(image).items() if key != "png"},
        png="A" * MAX_PNG_BASE64,
    )
    assert len(WorkerSuccess(result=result).model_dump_json().encode()) < 8 * 1024 * 1024
