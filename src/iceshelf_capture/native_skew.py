"""Child-only second measurement of the page skew: a projection profile (#88).

Tesseract's layout analysis answers 0.0 or finds no line at all when a page is turned too far
or holds too few lines. This measurement needs no line model: ink of upright text falls into
separate pixel rows, so the differences between neighbouring rows are largest at the angle
that levels the text. It only measures; ``skew_comparison`` decides what counts.
"""

import math

from PIL import Image, ImageFilter

from iceshelf_capture.models_observation import PROFILE_LIMIT

# Pixels of the reduced page: enough for 6 pt lines on A4, and it bounds the time per page.
FINE_PIXELS = 1_400_000
COARSE_STEP, FINE_STEP = 0.5, 0.1
RIVAL_DISTANCE = 2.0


def _ink(image: Image.Image, pixels: int) -> Image.Image:
    """The page reduced to *pixels*, as ink on empty paper."""
    scale = min(1.0, math.sqrt(pixels / (image.width * image.height)))
    size = tuple(max(1, round(side * scale)) for side in image.size)
    page = image.convert("L").resize(size, Image.Resampling.BOX)
    histogram, seen, paper = page.histogram(), 0, 255
    for level, count in enumerate(histogram):
        seen += count
        if seen * 2 >= size[0] * size[1]:
            paper = level
            break
    ink = page.point([max(0, paper - level) for level in range(256)])
    # Turning resamples every angle but 0; without this blur the unturned page would look sharper
    # than all others and win too often.
    return ink.filter(ImageFilter.BoxBlur(1))


def _steps(ink: Image.Image, clockwise: float) -> int:
    turned = ink.rotate(-clockwise, Image.Resampling.BILINEAR, fillcolor=0)
    rows = turned.reduce((turned.width, 1)).tobytes()
    return sum((upper - lower) ** 2 for upper, lower in zip(rows, rows[1:], strict=False))


def profile_skew(image: Image.Image) -> tuple[float, float, float]:
    """The clockwise correction, how far it stands out, and the share of the strongest rival."""
    ink = _ink(image, FINE_PIXELS)
    count = round(PROFILE_LIMIT / COARSE_STEP)
    angles = [step * COARSE_STEP for step in range(-count, count + 1)]
    scores = [_steps(ink, angle) for angle in angles]
    best = max(range(len(angles)), key=lambda index: (scores[index], -abs(angles[index])))
    usual = sorted(scores)[len(scores) // 2]
    # Another peak far from the best one: a second direction on the page, such as a tilted stamp.
    rivals = [
        score
        for index, score in enumerate(scores)
        if abs(angles[index] - angles[best]) >= RIVAL_DISTANCE
        and score >= max(scores[max(0, index - 1) : index + 2])
    ]
    lead = scores[best] - usual
    rival = max(0, max(rivals, default=usual) - usual) / lead if lead else 0.0
    near = [round(angles[best] + step * FINE_STEP, 1) for step in range(-5, 6)]
    fine = {angle: _steps(ink, angle) for angle in near if abs(angle) <= PROFILE_LIMIT}
    degrees = max(fine, key=lambda angle: (fine[angle], -abs(angle)))
    return degrees, round(fine[degrees] / max(usual, 1), 3), round(min(rival, 1.0), 3)
