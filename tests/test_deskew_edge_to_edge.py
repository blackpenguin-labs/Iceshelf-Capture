"""Fitted deskew (plan/5) of raster pages whose ink reaches the page edge (#136).

The fresh post-apply verification renders the source and the derivative and requires the
derivative to show ink wherever the matrix maps source ink. Within the documented
``CROP_TOLERANCE_PT`` of the CropBox edge, rendering clips and anti-aliases a thin sliver
of a rotated image, so those positions are not required (they were, which rejected a
page whose scan border touches the edge as ``OUTPUT_INVALID`` although nothing was lost).
"""

import io

import pytest
from PIL import Image, ImageDraw

from iceshelf_capture.batch_compose import create_batch_plan
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.geometry import RasterGeometry
from iceshelf_capture.models_batch import LayoutOutputV2, LayoutV2
from iceshelf_capture.native_deskew_mapping import mapped_foreground_ok

IDENTITY = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)


def raster_pdf(margin: int) -> bytes:
    """One synthetic 595 x 842 pt RGB raster page: a 2 px frame at ``margin`` px plus text."""
    image = Image.new("RGB", (595, 842), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((margin, margin, 594 - margin, 841 - margin), outline="black", width=2)
    draw.text((100, 200), "SCANNED PAGE", fill="black")
    buffer = io.BytesIO()
    image.save(buffer, "PDF", resolution=72)
    return buffer.getvalue()


def deskew_layout() -> LayoutV2:
    return LayoutV2(schema_version="layout/2", outputs=(LayoutOutputV2(pages=("1:1~0.41",)),))


@pytest.mark.parametrize(("margin", "schema"), [(30, "plan/4"), (0, "plan/5")])
def test_edge_to_edge_raster_page_applies(tmp_path, margin, schema):
    source = tmp_path / "scan.pdf"
    source.write_bytes(raster_pdf(margin))
    plan = create_batch_plan([source], deskew_layout())
    assert plan.schema_version == schema
    if schema == "plan/5":
        assert plan.outputs[0].pages[0].deskew_scale < 1.0
    manifest = apply_batch_plan(plan, [source], tmp_path / "out")
    assert manifest.outputs[0].pages[0].deskew is not None


def geometry() -> RasterGeometry:
    return RasterGeometry(
        media_box=(0.0, 0.0, 100.0, 100.0),
        crop_box=(0.0, 0.0, 100.0, 100.0),
        rotation_clockwise=0,
        dpi=72.0,
        width_px=100,
        height_px=100,
    )


def ink(box) -> Image.Image:
    image = Image.new("L", (100, 100), 0)
    image.paste(255, box)
    return image


BOUNDS = (0.0, 0.0, 100.0, 100.0)


def test_ink_missing_within_the_edge_tolerance_is_not_required():
    # Ink in the leftmost px of the page, absent from the derivative: clipped at the edge.
    sliver = ink((0, 20, 1, 80))
    assert mapped_foreground_ok(sliver, geometry(), ink((0, 0, 0, 0)), geometry(), IDENTITY, BOUNDS)


def test_ink_missing_beyond_the_edge_tolerance_is_still_required():
    inner = ink((3, 20, 5, 80))
    assert not mapped_foreground_ok(
        inner, geometry(), ink((0, 0, 0, 0)), geometry(), IDENTITY, BOUNDS
    )
