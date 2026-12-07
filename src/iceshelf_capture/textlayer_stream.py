"""Deterministic invisible text program and line geometry (native-free)."""

import math

from iceshelf_capture.errors import CaptureError
from iceshelf_capture.models_textlayer import LayerPage

# Persisted name: kept across the rename to iceshelf-capture (ADR 0006, decision 2).
FONT_NAME = "/SPCAPText"


def alphabet(pages) -> dict[str, int]:
    characters = sorted({c for page in pages for line in page.lines for c in line.text})
    if len(characters) > 65534 or any(0xD800 <= ord(c) <= 0xDFFF for c in characters):
        raise CaptureError("Text layer has an unsupported character repertoire.")
    return {character: index for index, character in enumerate(characters, 1)}


def program(page: LayerPage, codes: dict[str, int]) -> bytes:
    """Map the ordered OCR quad (display TL, TR, BR, BL) back to user space.

    The quad already undoes the recognition raster's /Rotate. Its edges retain
    the displayed reading direction, even when composition rotates the page
    again. Applying /Rotate here again would double-rotate the text.
    Font advances are 1000 units; Tz fits N advances to the line width.
    """
    mx0, _, _, my1 = page.media_box
    commands = ["Q"]
    for line in page.lines:
        points = [(mx0 + x, my1 - y) for x, y in line.polygon]
        if not all(math.isfinite(v) for point in points for v in point):
            raise CaptureError("Text layer polygon must be finite.")
        top_left, top_right, _, bottom_left = points
        dx, dy = top_right[0] - top_left[0], top_right[1] - top_left[1]
        ux, uy = top_left[0] - bottom_left[0], top_left[1] - bottom_left[1]
        width, height = math.hypot(dx, dy), math.hypot(ux, uy)
        if min(width, height) <= 0:
            raise CaptureError("Text layer polygon must have positive dimensions.")
        right, up = (dx / width, dy / width), (ux / height, uy / height)
        x, y = bottom_left
        scale = 100 * width / (len(line.text) * height)
        encoded = "".join(f"{codes[c]:04X}" for c in line.text)
        commands.extend(
            [
                "BT",
                f"{FONT_NAME} {height:.8f} Tf",
                "3 Tr",
                f"{scale:.8f} Tz",
                f"{right[0]:.8f} {right[1]:.8f} {up[0]:.8f} {up[1]:.8f} {x:.8f} {y:.8f} Tm",
                f"<{encoded}> Tj",
                "ET",
            ]
        )
    return ("\n".join([*commands, ""])).encode("ascii")
