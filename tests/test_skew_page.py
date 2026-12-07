"""Real layout measurement with an upright letterhead and a skewed body."""

import pytest
from PIL import Image, ImageDraw, ImageFont

from iceshelf_capture.native_tesseract import Tesseract

pytestmark = pytest.mark.tessdata


def test_level_letterhead_does_not_hide_skewed_body():
    font = ImageFont.load_default(size=36)
    page = Image.new("L", (2480, 3508), 255)
    ImageDraw.Draw(page).text(
        (180, 200), "SMARTPAPER LETTERHEAD: upright header", font=font, fill=0
    )
    body = Image.new("L", (2100, 2400), 255)
    draw = ImageDraw.Draw(body)
    for index in range(28):
        draw.text(
            (60, 80 + index * 70),
            f"Invoice line {index:02}: synthetic text for whole-page skew measurement.",
            font=font,
            fill=0,
        )
    body = body.rotate(2.5, resample=Image.Resampling.BICUBIC, fillcolor=255)
    page.paste(body, (180, 600))
    engine = Tesseract(("eng",))
    try:
        assert engine.skew(page, 300) == pytest.approx(2.5, abs=0.3)
    finally:
        engine.close()
