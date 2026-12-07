"""Similarity registration: fitting, residuals, turn math, and the acceptance limits."""

import math

import pytest

from corpus.scansim import Distortion
from iceshelf_capture.registration import (
    MAX_TURN_DEVIATION_DEG,
    MIN_ANCHORS,
    SCALE_BAND,
    Similarity,
    evaluate_acceptance,
    fit_similarity,
    register,
    turn_point,
    wrap_degrees,
)

CORNER_PAIRS = (
    ((40.0, 40.0), (41.0, 39.0)),
    ((550.0, 40.0), (551.0, 41.5)),
    ((550.0, 800.0), (549.0, 801.0)),
    ((40.0, 800.0), (41.5, 799.0)),
)
SIZE = (595.2756, 841.8898)


def test_fit_recovers_identity_from_noisy_pairs():
    similarity = fit_similarity(CORNER_PAIRS)
    assert similarity.scale == pytest.approx(1.0, abs=0.02)
    assert similarity.angle_degrees == pytest.approx(0.0, abs=1.0)
    assert max(similarity.residuals(CORNER_PAIRS)) < 2.0


def test_fit_recovers_rotation_scale_and_translation():
    source = ((0.0, 0.0), (100.0, 0.0), (0.0, 50.0))
    truth = Similarity(scale=1.5, angle_degrees=90.0, tx=300.0, ty=400.0)
    pairs = [(point, truth.map_point(point)) for point in source]
    fitted = fit_similarity(pairs)
    assert fitted.scale == pytest.approx(1.5)
    assert fitted.angle_degrees == pytest.approx(90.0)
    assert fitted.tx == pytest.approx(300.0)
    assert fitted.ty == pytest.approx(400.0)
    assert fitted.residuals(pairs) == (0.0, 0.0, 0.0)


def test_map_box_is_clockwise_from_the_top_left():
    similarity = Similarity(scale=1.0, angle_degrees=0.0, tx=0.0, ty=0.0)
    assert similarity.map_box((10.0, 20.0, 30.0, 40.0)) == (
        (10.0, 20.0),
        (30.0, 20.0),
        (30.0, 40.0),
        (10.0, 40.0),
    )
    rotated = Similarity(scale=1.0, angle_degrees=180.0, tx=0.0, ty=0.0)
    mapped = rotated.map_box((10.0, 20.0, 30.0, 40.0))
    assert mapped[0] == pytest.approx((-10.0, -20.0))
    assert mapped[2] == pytest.approx((-30.0, -40.0))


def test_inverse_round_trips_points_and_boxes():
    similarity = Similarity(scale=1.02, angle_degrees=-7.5, tx=12.0, ty=-34.0)
    point = (198.4, 433.7)
    there = similarity.map_point(point)
    assert similarity.inverse().map_point(there) == pytest.approx(point)
    box = (198.4, 433.7, 524.4, 459.2)
    corners = ((box[0], box[1]), (box[2], box[1]), (box[2], box[3]), (box[0], box[3]))
    round_trip = tuple(similarity.inverse().map_point(corner) for corner in similarity.map_box(box))
    for mapped, want in zip(round_trip, corners, strict=True):
        assert mapped == pytest.approx(want)


def test_residuals_expose_a_wrong_pair():
    pairs = list(CORNER_PAIRS)
    similarity = fit_similarity(pairs)
    shifted = pairs + [((300.0, 300.0), (320.0, 300.0))]
    refit = fit_similarity(shifted)
    assert max(refit.residuals(shifted)) > 10.0
    assert max(similarity.residuals(CORNER_PAIRS)) < 2.0


@pytest.mark.parametrize(
    "pairs",
    [
        (),
        (((10.0, 10.0), (12.0, 12.0)),),
        (((10.0, 10.0), (11.0, 10.0)), ((10.0, 10.0), (13.0, 11.0))),  # source collapses
        (((10.0, 10.0), (12.0, 12.0)), ((20.0, 20.0), (12.0, 12.0))),  # target collapses
    ],
)
def test_degenerate_fits_are_rejected(pairs):
    with pytest.raises(ValueError):
        fit_similarity(pairs)


def test_turn_point_matches_the_scan_simulation():
    # Distortion.map and turn_point share the counterclockwise-on-paper convention.
    for degrees in (0.0, -2.0, 90.0, 180.0, 267.0):
        distortion = Distortion(skew_degrees=degrees)
        for point in ((42.5, 42.5), (300.0, 500.0)):
            assert turn_point(point, (SIZE[0] / 2, SIZE[1] / 2), degrees) == pytest.approx(
                distortion.map(point, SIZE)
            )


def test_register_accepts_a_complete_tight_fit():
    acceptance = register(CORNER_PAIRS, anchors_total=4, residual_limit=4.0)
    assert acceptance.accepted
    assert acceptance.turn == 0
    assert acceptance.reasons == ()
    assert acceptance.skew_degrees == pytest.approx(0.0, abs=1.0)


def test_acceptance_rejects_missing_and_sparse_anchors():
    acceptance = evaluate_acceptance(
        fit_similarity(CORNER_PAIRS[:3]),
        anchors_total=4,
        anchors_found=3,
        max_residual=1.0,
        residual_limit=4.0,
    )
    assert not acceptance.accepted
    assert any("anchors missing" in reason for reason in acceptance.reasons)
    sparse = evaluate_acceptance(
        fit_similarity(CORNER_PAIRS[:2]),
        anchors_total=2,
        anchors_found=2,
        max_residual=0.0,
        residual_limit=4.0,
    )
    assert not sparse.accepted
    assert any(f"fewer than {MIN_ANCHORS}" in reason for reason in sparse.reasons)


def test_acceptance_rejects_large_residuals():
    acceptance = evaluate_acceptance(
        Similarity(scale=1.0, angle_degrees=0.0, tx=0.0, ty=0.0),
        anchors_total=4,
        anchors_found=4,
        max_residual=5.2,
        residual_limit=4.0,
    )
    assert not acceptance.accepted
    assert any("residual" in reason for reason in acceptance.reasons)


@pytest.mark.parametrize("scale", [0.5, 0.96, 1.04, 1.5])
def test_acceptance_rejects_scales_outside_the_band(scale):
    acceptance = evaluate_acceptance(
        Similarity(scale=scale, angle_degrees=0.0, tx=0.0, ty=0.0),
        anchors_total=4,
        anchors_found=4,
        max_residual=0.0,
        residual_limit=4.0,
    )
    assert not acceptance.accepted
    assert any(
        f"scale {scale:.3f} outside {SCALE_BAND[0]:g}..{SCALE_BAND[1]:g}" in reason
        for reason in acceptance.reasons
    )


@pytest.mark.parametrize("angle,turn,skew", [(0.0, 0, 0.0), (91.0, 90, 1.0), (-178.0, 180, 2.0)])
def test_acceptance_keeps_near_cardinal_rotation(angle, turn, skew):
    acceptance = evaluate_acceptance(
        Similarity(scale=1.0, angle_degrees=angle, tx=0.0, ty=0.0),
        anchors_total=4,
        anchors_found=4,
        max_residual=0.0,
        residual_limit=4.0,
    )
    assert acceptance.accepted
    assert acceptance.turn == turn
    assert acceptance.skew_degrees == pytest.approx(skew)
    assert abs(acceptance.skew_degrees) <= MAX_TURN_DEVIATION_DEG


@pytest.mark.parametrize("angle", [20.0, 59.0, -23.5, 123.0])
def test_acceptance_rejects_rotation_far_from_every_turn(angle):
    acceptance = evaluate_acceptance(
        Similarity(scale=1.0, angle_degrees=angle, tx=0.0, ty=0.0),
        anchors_total=4,
        anchors_found=4,
        max_residual=0.0,
        residual_limit=4.0,
    )
    assert not acceptance.accepted
    assert any("deviates" in reason for reason in acceptance.reasons)
    assert -180.0 <= wrap_degrees(angle) < 180.0


def test_equivalent_accepted_fits_count_as_one_registration():
    """Fits that differ only by noise do not make a page ambiguous."""
    from iceshelf_capture.registration import registrations_differ

    center = (SIZE[0] / 2, SIZE[1] / 2)
    first = Similarity(scale=1.0, angle_degrees=0.5, tx=10.0, ty=20.0)
    there = first.map_point(center)
    # The same registration up to noise: 0.9 degrees apart, centers 1 pt apart.
    angle = -0.4
    cos_a, sin_a = math.cos(math.radians(angle)), math.sin(math.radians(angle))
    second = Similarity(
        scale=1.0,
        angle_degrees=angle,
        tx=there[0] + 1.0 - (cos_a * center[0] - sin_a * center[1]),
        ty=there[1] - (sin_a * center[0] + cos_a * center[1]),
    )
    assert not registrations_differ(first, second, template_center=center, residual_limit=4.0)


@pytest.mark.parametrize(
    "first,second",
    [
        # The 180 degree symmetric twin of one page: a different registration.
        (
            Similarity(scale=1.0, angle_degrees=0.0, tx=0.0, ty=0.0),
            Similarity(scale=1.0, angle_degrees=180.0, tx=595.3, ty=841.9),
        ),
        # Rotation more than one degree apart.
        (
            Similarity(scale=1.0, angle_degrees=0.0, tx=0.0, ty=0.0),
            Similarity(scale=1.0, angle_degrees=5.0, tx=0.0, ty=0.0),
        ),
        # Same rotation, but the mapped template center differs by more than the limit.
        (
            Similarity(scale=1.0, angle_degrees=0.0, tx=0.0, ty=0.0),
            Similarity(scale=1.0, angle_degrees=0.0, tx=12.0, ty=0.0),
        ),
    ],
)
def test_materially_different_fits_are_ambiguous(first, second):
    from iceshelf_capture.registration import registrations_differ

    center = (SIZE[0] / 2, SIZE[1] / 2)
    assert registrations_differ(first, second, template_center=center, residual_limit=4.0)
