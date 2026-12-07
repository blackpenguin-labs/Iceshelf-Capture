"""Deskew and plain composition when the CropBox exceeds the MediaBox (#19).

PDFium renders and clips the displayed page to the intersection of the CropBox and
the MediaBox, so a layout/2 deskew check must size and map its raster from that
intersection; the raw CropBox only anchors the recorded deskew matrix.
"""

import io
import json

import pikepdf
import pytest
from deskew_fixtures import center_block, image_page

from iceshelf_capture.batch_compose import create_batch_plan, parse_layout
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.models_batch import PlanV4
from iceshelf_capture.native_ops import content_streams

DEGREES = 1.00


def cropped_scan(path, crop, rotation):
    """A small scanned page whose CropBox may extend beyond its MediaBox."""
    data = image_page(lambda image: center_block(image, size=30), page=(200.0, 300.0), dpi=72)
    with pikepdf.open(io.BytesIO(data)) as pdf:
        page = pdf.pages[0]
        page.cropbox = crop
        page.rotate(rotation, relative=False)
        pdf.save(path)
    return path


def layout(schema, reference):
    return parse_layout(
        json.dumps({"schema_version": schema, "outputs": [{"pages": [reference]}]}).encode()
    )


# All four /Rotate values run here. The 180-degree inside-CropBox case used to fail the
# mapped-foreground share gate (41 of 4032 required pixels missed against
# MIN_MAPPED_SHARE 0.99). Cause, measured with a 1.00 degree deskew of a centered block
# whose centroid the rotation must preserve: PDFium renders a matrix-rotated image
# XObject offset from its mathematical position by a rotation-dependent 0.4-1.6 px
# (at /Rotate 180 about +1.6 px right and +1.1 px down at 150 DPI), and the check
# sampled source pixels at their corners, so truncation added up to a pixel of bias
# the other way. Sampling pixel centers (native_deskew_mapping) removes that bias
# (misses 41 -> 10, thresholds unchanged); the residual is the genuine renderer offset
# (see test_deskew_mapping_rotation.py for the matrix, ink-preservation, and
# lost-ink controls).
@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
@pytest.mark.parametrize(
    "crop",
    [(20, 30, 180, 270), (-20, -30, 220, 330), (20, 30, 220, 330)],
    ids=["inside", "outside", "partial"],
)
def test_batch_uses_visible_crop_intersection(tmp_path, rotation, crop):
    source = cropped_scan(tmp_path / "source.pdf", crop, rotation)
    before = source.read_bytes()

    plain = create_batch_plan([source], layout("layout/1", "1:1"))
    apply_batch_plan(plain, [source], tmp_path / "plain")

    plan = create_batch_plan([source], layout("layout/2", f"1:1~{DEGREES:.2f}"))
    # The centered ink fits the visible intersection without any fit scale.
    assert isinstance(plan, PlanV4)
    out = tmp_path / "deskew"
    apply_batch_plan(plan, [source], out)

    # The source is never rewritten: same bytes, same boxes on the derivative.
    assert source.read_bytes() == before
    with pikepdf.open(source) as original, pikepdf.open(out / "result-1.pdf") as derivative:
        source_page, run_page = original.pages[0], derivative.pages[0]
        assert [float(value) for value in run_page.mediabox] == [
            float(value) for value in source_page.mediabox
        ]
        assert [float(value) for value in run_page.cropbox] == [
            float(value) for value in source_page.cropbox
        ]
        # Exactly the P and S deskew wrappers were added around the source program.
        assert len(content_streams(run_page)) == len(content_streams(source_page)) + 2
