"""Foreground-aware truncation check: light and colored content counts (#12).

The truncation check must see every mark the deskew could cut, not only dark gray ink:
a light-gray margin note or a colored stamp near the page edge is foreground under the
documented paper-level/channel-spread test, so a deskew that would cut it is rejected
at compose. A page without a clear paper level is rejected with ``uncertain_paper``
instead of being judged on an unreliable foreground. The ordinary skewed scan (dark
ink, clear paper) stays accepted; see test_deskew_apply.py for the full accept path.
"""

import pytest
from deskew_fixtures import SKEW, center_block, corner_note, image_page

from iceshelf_capture.batch_compose import create_batch_plan
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.models_batch import LayoutOutputV2, LayoutV2


def deskew_layout():
    return LayoutV2(
        schema_version="layout/2",
        outputs=(LayoutOutputV2(pages=(f"1:1~{SKEW:.2f}",)),),
    )


def test_light_gray_margin_note_rejects_the_deskew(tmp_path):
    # Gray 180 is invisible to a dark-ink test (< 128) but clearly darker than paper.
    path = tmp_path / "light-gray.pdf"
    path.write_bytes(image_page(lambda image: (center_block(image), corner_note(image))))
    with pytest.raises(CaptureError) as excinfo:
        create_batch_plan([path], deskew_layout(), min_fit_scale=0.98)
    message = str(excinfo.value)
    assert f"1:1~{SKEW:.2f}" in message and "outside" in message and "CropBox" in message


def test_colored_stamp_rejects_the_deskew(tmp_path):
    # Light blue (170, 200, 255) is neither dark nor gray; only its channel spread
    # (85 gray levels) makes it foreground.
    path = tmp_path / "colored.pdf"
    path.write_bytes(
        image_page(
            lambda image: (
                center_block(image),
                corner_note(image, value=(170, 200, 255)),
            ),
            mode="RGB",
        )
    )
    with pytest.raises(CaptureError) as excinfo:
        create_batch_plan([path], deskew_layout(), min_fit_scale=0.98)
    message = str(excinfo.value)
    assert f"1:1~{SKEW:.2f}" in message and "outside" in message and "CropBox" in message


def test_page_without_clear_paper_level_rejects_the_deskew(tmp_path):
    # The whole page is mid-gray (150): the paper level estimate is below
    # MIN_PAPER_LEVEL, so the deskew is rejected instead of checked unreliably.
    def uniform_gray(image):
        image.paste(150, (0, 0, image.width, image.height))
        center_block(image)

    path = tmp_path / "uniform.pdf"
    path.write_bytes(image_page(uniform_gray))
    with pytest.raises(CaptureError) as excinfo:
        create_batch_plan([path], deskew_layout())
    assert "no clear paper level" in str(excinfo.value)


def test_colored_stamp_well_inside_is_accepted(tmp_path):
    # The same colored stamp in the page center is foreground but never leaves the
    # CropBox, so the deskew is accepted.
    def stamp_inside(image):
        center_block(image)
        width, height = image.size
        image.paste(
            (170, 200, 255),
            (width // 2 - 60, height // 2 - 60, width // 2 + 60, height // 2 + 60),
        )

    path = tmp_path / "inside.pdf"
    path.write_bytes(image_page(stamp_inside, mode="RGB"))
    plan = create_batch_plan([path], deskew_layout())
    assert plan.outputs[0].pages[0].deskew_degrees == SKEW
