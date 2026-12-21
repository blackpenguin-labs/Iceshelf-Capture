"""Deskew fit contract: matrix, floor, and versioned scale bounds (#71, #49)."""

import math

import pytest
from pydantic import ValidationError

from iceshelf_capture import batch_compose
from iceshelf_capture.batch_planning import digest_batch_plan
from iceshelf_capture.deskew import (
    CROP_TOLERANCE_PT,
    DEFAULT_MIN_FIT_SCALE,
    deskew_matrix,
    fit_scale,
    margin_pt,
    valid_scale,
)
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.models import SourceDocument
from iceshelf_capture.models_batch import (
    DeskewRecordV5,
    DeskewRecordV6,
    InputDocument,
    OccurrenceV5,
    OccurrenceV6,
    OutputDocumentV5,
    PlanV4,
    PlanV5,
)
from iceshelf_capture.plan_io import parse_plan

CROP = (0.0, 0.0, 600.0, 800.0)


def legacy_matrix(degrees, crop):
    """The pre-fit (plan/4) formula, written out independently of deskew_matrix."""
    x0, y0, x1, y1 = crop
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    cos, sin = math.cos(math.radians(degrees)), math.sin(math.radians(degrees))
    return tuple(
        round(v, 6)
        for v in (cos, -sin, sin, cos, cx - cos * cx - sin * cy, cy + sin * cx - cos * cy)
    )


@pytest.mark.parametrize("degrees", [0.41, -1.03, 2.5, 10.0])
@pytest.mark.parametrize("crop", [CROP, (100000.0, 100000.0, 100595.0, 100842.0)])
def test_unit_scale_is_the_legacy_matrix(degrees, crop):
    assert deskew_matrix(degrees, crop) == legacy_matrix(degrees, crop)
    assert deskew_matrix(degrees, crop, 1.0) == legacy_matrix(degrees, crop)


def test_scaled_matrix_keeps_the_center_and_scales_distances():
    matrix = deskew_matrix(1.0, CROP, 0.98)
    a, b, c, d, e, f = matrix
    assert math.isclose(math.hypot(a, b), 0.98, abs_tol=1e-6)
    assert math.isclose(a * d - b * c, 0.98**2, abs_tol=1e-5)
    assert math.isclose(a * 300 + c * 400 + e, 300, abs_tol=1e-3)
    assert math.isclose(b * 300 + d * 400 + f, 400, abs_tol=1e-3)


@pytest.mark.parametrize("scale", [0.8999, 0.97991, 1.0001, 0.0, math.nan, math.inf])
def test_scale_outside_the_fit_bounds_is_refused(scale):
    assert not valid_scale(scale)
    with pytest.raises(ValueError, match="fit bounds"):
        deskew_matrix(1.0, CROP, scale)


def edge_points(inset):
    # Foreground along the left and right edges of a 600 x 800 page.
    return [(inset, float(y)) for y in range(0, 801, 20)] + [
        (600.0 - inset, float(y)) for y in range(0, 801, 20)
    ]


def test_pure_rotation_that_fits_keeps_scale_one():
    scale, margin = fit_scale(0.1, CROP, edge_points(40.0))
    assert scale == 1.0 and margin >= -CROP_TOLERANCE_PT


def test_borderline_margin_rounds_like_apply_and_keeps_scale_one():
    # -2.0004 pt rounds to the tolerance at three decimals: Apply accepts it unscaled, so
    # compose must not turn the plan into plan/5 for it.
    scale, margin = fit_scale(0.0, CROP, [(-(CROP_TOLERANCE_PT + 0.0004), 400.0)])
    assert scale == 1.0 and margin == -CROP_TOLERANCE_PT


def test_fit_is_quantized_rounded_down_and_verified_with_the_written_matrix():
    points = edge_points(0.0)
    scale, margin = fit_scale(0.41, CROP, points)
    assert DEFAULT_MIN_FIT_SCALE < scale < 1.0
    assert scale == round(scale, 4)
    matrix = deskew_matrix(0.41, CROP, scale)
    # Margins are compared at three decimals, like Apply compares them.
    assert round(min(margin_pt(matrix, CROP, p) for p in points), 3) == margin
    assert margin >= -CROP_TOLERANCE_PT
    # One quantum less is wasteful but also fits; one quantum more must not fit.
    larger = deskew_matrix(0.41, CROP, round(scale + 0.0001, 4))
    assert round(min(margin_pt(larger, CROP, p) for p in points), 3) < -CROP_TOLERANCE_PT


def test_fit_beyond_the_minimum_scale_reports_the_overshoot():
    scale, margin = fit_scale(3.0, CROP, [(0.0, 0.0), (600.0, 800.0)])
    assert scale == DEFAULT_MIN_FIT_SCALE and margin < -CROP_TOLERANCE_PT


def occurrence(**fields):
    return OccurrenceV5(
        occurrence_id="output-1:page:1",
        output_page_number=1,
        source_page_id="input-1:page:1",
        **fields,
    )


def test_occurrence_scale_bounds():
    assert occurrence(deskew_degrees=0.41, deskew_scale=0.9961).deskew_scale == 0.9961
    assert occurrence().deskew_scale == 1.0
    assert occurrence(deskew_degrees=0.41).deskew_scale == 1.0
    for bad in (0.97, 1.01, 0.99615, math.nan):
        with pytest.raises(ValidationError):
            occurrence(deskew_degrees=0.41, deskew_scale=bad)
    # A scale below 1 only makes sense together with a deskew angle.
    with pytest.raises(ValidationError):
        occurrence(deskew_scale=0.99)


def test_record_scale_bounds():
    fields = dict(degrees=0.41, matrix=(1.0,) * 6, prefix_sha256="0" * 64, suffix_sha256="1" * 64)
    assert DeskewRecordV5(scale=0.99, **fields).scale == 0.99
    for bad in (0.5, 1.5, 0.99999):
        with pytest.raises(ValidationError):
            DeskewRecordV5(scale=bad, **fields)
    with pytest.raises(ValidationError):
        DeskewRecordV5(**fields)


def plan5(scale):
    source = SourceDocument(sha256="a" * 64, size_bytes=10, page_count=1)
    fields = dict(
        inputs=(InputDocument(input_id="input-1", source=source),),
        outputs=(
            OutputDocumentV5(
                output_id="output-1",
                file_name="result-1.pdf",
                pages=(occurrence(deskew_degrees=0.41, deskew_scale=scale),),
            ),
        ),
        exclusions=(),
    )
    draft = PlanV5(plan_digest="0" * 64, **fields)
    return PlanV5(plan_digest=digest_batch_plan(draft), **fields)


def test_plan_5_round_trips_and_binds_the_scale_in_its_digest():
    plan = plan5(0.9961)
    # Frozen from 0.2.0a2. The caller's floor is not part of the plan.
    assert plan.plan_digest == "6bce07c970f4870cf4b23523bc610119e63d7d1660938a9ca90b2c911bca65c8"
    parsed = parse_plan(plan.model_dump_json().encode())
    assert isinstance(parsed, PlanV5) and parsed == plan
    assert plan.plan_digest != plan5(0.9962).plan_digest
    tampered = plan.model_dump_json().replace("0.9961", "0.9962").encode()
    with pytest.raises(Exception, match="digest mismatch"):
        parse_plan(tampered)
    assert PlanV4.model_fields["schema_version"].default == "plan/4"


def test_wider_bounds_are_exclusive_to_the_new_schema():
    fields = occurrence(deskew_degrees=2.2).model_dump(exclude={"deskew_scale"})
    record = dict(degrees=2.2, matrix=(1.0,) * 6, prefix_sha256="0" * 64, suffix_sha256="1" * 64)
    for scale in (0.90, 0.9543, 0.9799, 1.0):
        assert OccurrenceV6(**fields, deskew_scale=scale).deskew_scale == scale
        assert DeskewRecordV6(**record, scale=scale).scale == scale
    for scale in (0.8999, 1.0001, 0.95123, math.inf, math.nan):
        with pytest.raises(ValidationError):
            OccurrenceV6(**fields, deskew_scale=scale)
        with pytest.raises(ValidationError):
            DeskewRecordV6(**record, scale=scale)
    with pytest.raises(ValidationError):
        occurrence(deskew_degrees=2.2, deskew_scale=0.9799)
    with pytest.raises(ValidationError):
        DeskewRecordV5(**record, scale=0.9799)
    with pytest.raises(ValidationError):
        OccurrenceV6(**{**fields, "deskew_degrees": 0.0}, deskew_scale=0.95)
    with pytest.raises(ValidationError):
        DeskewRecordV6(**{**record, "degrees": 0.0}, scale=0.95)


@pytest.mark.parametrize("floor", [0.8999, 1.0001, 0.95555, math.nan, math.inf, True, None, "0.95"])
def test_invalid_floor_fails_before_reading_any_source(tmp_path, monkeypatch, floor):
    layout = batch_compose.parse_layout(
        b'{"schema_version":"layout/2","outputs":[{"pages":["1:1~2.2"]}]}'
    )
    monkeypatch.setattr(batch_compose, "_snapshot", lambda _: pytest.fail("read source"))
    with pytest.raises(CaptureError, match="min_fit_scale"):
        batch_compose.create_batch_plan([tmp_path / "scan.pdf"], layout, min_fit_scale=floor)


def test_visible_intersection_uses_the_same_floor_as_the_declared_crop():
    from iceshelf_capture.native_deskew import _fit_visible_scale

    bounds = (-20.0, -30.0, 620.0, 830.0)
    points = edge_points(0.0)
    scale, margin = _fit_visible_scale(2.2, bounds, CROP, points, 0.95)
    assert 0.95 <= scale < 0.98 and margin >= -CROP_TOLERANCE_PT
    scale, margin = _fit_visible_scale(2.2, bounds, CROP, points, 0.98)
    assert scale == 0.98 and margin < -CROP_TOLERANCE_PT
    matrix = deskew_matrix(2.2, bounds, scale)
    assert margin == round(min(margin_pt(matrix, CROP, p) for p in points), 3)
