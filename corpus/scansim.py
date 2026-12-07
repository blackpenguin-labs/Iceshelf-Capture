"""Deterministic scan simulation: turn template pages into scanner-like raster pages.

Stands in for printed-and-scanned sheets until real scans exist (#4). Each page is rendered at
300 DPI in grayscale, then skewed, shifted, blurred, noised, reduced in contrast, and JPEG
compressed, and written back as an image-only A4 page (no text layer). ``Distortion.map``
maps template ``page-points/1`` to the simulated page, so template labels (code boxes,
anchors, zones) stay usable as expected values.

Usage: python -m corpus.scansim INPUT.pdf OUTPUT.pdf [--skew DEG] [--seed N] ...
"""

import argparse
import io
import math
import random
import sys
from collections.abc import Sequence
from pathlib import Path

import pikepdf
import pypdfium2 as pdfium
from PIL import Image, ImageChops, ImageEnhance, ImageFilter
from pydantic import Field

from corpus.labels import Record

DPI = 300
SCALE = DPI / 72


class Distortion(Record):
    """Applied to the rendered page about its center: rotate, then shift (points)."""

    skew_degrees: float = 0.0  # counterclockwise as seen on the page, like a tilted sheet
    upside_down: bool = False
    shift: tuple[float, float] = (0.0, 0.0)  # x right, y down, in points
    blur_radius: float = 0.0  # pixels at 300 DPI
    noise_amplitude: float = Field(default=0.0, ge=0, le=128)  # max gray-level deviation
    contrast: float = 1.0
    jpeg_quality: int = 85

    def map(self, point: tuple[float, float], size: tuple[float, float]) -> tuple[float, float]:
        """Template page point to its position on the simulated page (both page-points/1)."""
        cx, cy = size[0] / 2, size[1] / 2
        angle = math.radians(self.skew_degrees + (180 if self.upside_down else 0))
        dx, dy = point[0] - cx, point[1] - cy
        # y points down, so a counterclockwise turn on paper is clockwise in these axes.
        x = cx + dx * math.cos(angle) + dy * math.sin(angle)
        y = cy - dx * math.sin(angle) + dy * math.cos(angle)
        return (x + self.shift[0], y + self.shift[1])


def _distort(image: Image.Image, distortion: Distortion, seed: int) -> Image.Image:
    angle = distortion.skew_degrees + (180 if distortion.upside_down else 0)
    # Whole pixels only (at most 0.12 pt off the labeled shift).
    shift = (round(distortion.shift[0] * SCALE), round(distortion.shift[1] * SCALE))
    image = image.rotate(angle, resample=Image.Resampling.BICUBIC, translate=shift, fillcolor=255)
    if distortion.contrast != 1.0:
        image = ImageEnhance.Contrast(image).enhance(distortion.contrast)
    if distortion.blur_radius:
        image = image.filter(ImageFilter.GaussianBlur(distortion.blur_radius))
    if distortion.noise_amplitude:
        # Seeded uniform noise, so a simulation is reproducible byte for byte.
        raw = random.Random(seed).randbytes(image.width * image.height)
        factor = distortion.noise_amplitude / 128
        noise = Image.frombytes("L", image.size, raw).point(
            lambda value: round(128 + (value - 128) * factor)
        )
        image = ImageChops.add(image, noise, offset=-128)
    return image


def simulate(data: bytes, distortions: Sequence[Distortion], *, seed: int = 0) -> bytes:
    """One distortion per page (the last one repeats for any further pages)."""
    document = pdfium.PdfDocument(data)
    try:
        with pikepdf.Pdf.new() as pdf:
            for index in range(len(document)):
                page = document[index]
                width, height = page.get_width(), page.get_height()
                image = page.render(scale=SCALE, grayscale=True).to_pil().convert("L")
                page.close()
                distortion = distortions[min(index, len(distortions) - 1)]
                image = _distort(image, distortion, seed + index)
                buffer = io.BytesIO()
                image.save(buffer, "JPEG", quality=distortion.jpeg_quality)
                stream = pdf.make_stream(buffer.getvalue())
                stream.Type, stream.Subtype = pikepdf.Name.XObject, pikepdf.Name.Image
                stream.Width, stream.Height = image.size
                stream.ColorSpace, stream.BitsPerComponent = pikepdf.Name.DeviceGray, 8
                stream.Filter = pikepdf.Name.DCTDecode
                new = pdf.add_blank_page(page_size=(width, height))
                new.obj.Resources = pikepdf.Dictionary(
                    XObject=pikepdf.Dictionary(Scan=pdf.make_indirect(stream))
                )
                content = f"q {width:.4f} 0 0 {height:.4f} 0 0 cm /Scan Do Q"
                new.obj.Contents = pdf.make_stream(content.encode("ascii"))
            output = io.BytesIO()
            pdf.save(output, deterministic_id=True)
    finally:
        document.close()
    return output.getvalue()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Simulate a 300-DPI grayscale scan.")
    parser.add_argument("input", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--skew", type=float, default=0.0)
    parser.add_argument("--upside-down", action="store_true")
    parser.add_argument("--blur", type=float, default=0.0)
    parser.add_argument("--noise", type=float, default=0.0, help="Gray levels.")
    parser.add_argument("--contrast", type=float, default=1.0)
    parser.add_argument("--jpeg-quality", type=int, default=85)
    parser.add_argument("--seed", type=int, default=0)
    args = parser.parse_args(argv)
    distortion = Distortion(
        skew_degrees=args.skew,
        upside_down=args.upside_down,
        blur_radius=args.blur,
        noise_amplitude=args.noise,
        contrast=args.contrast,
        jpeg_quality=args.jpeg_quality,
    )
    data = simulate(args.input.read_bytes(), [distortion], seed=args.seed)
    with args.output.open("xb") as stream:
        stream.write(data)
    return 0


if __name__ == "__main__":
    sys.exit(main())
