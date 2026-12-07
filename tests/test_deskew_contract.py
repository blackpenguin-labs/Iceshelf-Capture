"""Deskew contract: layout/2 parsing, plan/4 angles, and the deterministic matrix (#12)."""

import json
import math

import pytest
from pydantic import ValidationError

from iceshelf_capture.batch_planning import digest_batch_plan
from iceshelf_capture.deskew import (
    deskew_matrix,
    format_suffix_degrees,
    map_page_polygon,
    map_user_point,
    margin_pt,
    prefix_stream,
)
from iceshelf_capture.models import SourceDocument
from iceshelf_capture.models_batch import (
    InputDocument,
    Layout,
    LayoutV2,
    OccurrenceV4,
    OutputDocumentV4,
    PlanV4,
)
from iceshelf_capture.publication import sha256

CROP = (0.0, 0.0, 595.2756, 841.8898)


def layout_v2(pages, exclusions=()):
    return LayoutV2.model_validate_json(
        json.dumps(
            {
                "schema_version": "layout/2",
                "outputs": [{"pages": pages}],
                "exclusions": [{"page": page, "reason": reason} for page, reason in exclusions],
            }
        )
    )


@pytest.mark.parametrize(
    ("reference", "accepted"),
    [
        ("1:1", True),
        ("1:3@180~-1.25+copy", True),
        ("3:2~-0.5", True),
        ("2:1~10", True),
        ("2:1~-10.00", True),
        ("1:1~2.5", True),
        ("1:1~0", False),
        ("1:1~-0", False),
        ("1:1~0.00", False),
        ("1:1~10.01", False),
        ("1:1~-10.005", False),
        ("1:1~0.001", False),
        ("1:1~11", False),
        ("1:1~1.25~2", False),
        ("1:1~-1.25+copy@90", False),
        ("1:1@450~-1.25", False),
    ],
)
def test_layout_reference_bounds(reference, accepted):
    if accepted:
        assert layout_v2([reference]).outputs[0].pages == (reference,)
    else:
        with pytest.raises(ValidationError):
            layout_v2([reference])


def test_layout_1_still_rejects_deskew_suffixes():
    with pytest.raises(ValidationError):
        Layout.model_validate_json(
            json.dumps(
                {
                    "schema_version": "layout/1",
                    "outputs": [{"pages": ["1:1~-1.25"]}],
                    "exclusions": [],
                }
            )
        )


def occurrence(degrees):
    return OccurrenceV4(
        occurrence_id="output-1:page:1",
        output_page_number=1,
        source_page_id="input-1:page:1",
        deskew_degrees=degrees,
    )


@pytest.mark.parametrize(
    ("degrees", "value"),
    [(0.0, 0.0), (2.5, 2.5), (-1.25, -1.25), (10.0, 10.0), (-0.01, -0.01)],
)
def test_occurrence_v4_accepts_bounded_angles(degrees, value):
    assert occurrence(degrees).deskew_degrees == value


@pytest.mark.parametrize("degrees", [0.001, -0.005, 10.01, 10.5, float("nan")])
def test_occurrence_v4_rejects_out_of_bound_angles(degrees):
    with pytest.raises(ValidationError):
        occurrence(degrees)


def test_plan_v4_digest_binds_deskew_degrees():
    def plan(degrees):
        built = PlanV4(
            schema_version="plan/4",
            inputs=(
                InputDocument(
                    input_id="input-1",
                    source=SourceDocument(sha256="0" * 64, size_bytes=1, page_count=1),
                ),
            ),
            outputs=(
                OutputDocumentV4(
                    output_id="output-1",
                    file_name="result-1.pdf",
                    pages=(occurrence(degrees),),
                ),
            ),
            exclusions=(),
            plan_digest="0" * 64,
        )
        return PlanV4.model_validate(
            {**built.model_dump(), "plan_digest": digest_batch_plan(built)}
        )

    assert plan(2.5).plan_digest != plan(-2.5).plan_digest
    assert plan(2.5).plan_digest == plan(2.5).plan_digest
    assert plan(0).outputs[0].pages[0].deskew_degrees == 0.0


def test_matrix_sign_and_center():
    # Positive degrees rotate the display clockwise, which is counterclockwise in user
    # space: the user x-axis must tilt toward -y (screen down) about the center.
    a, b, c, d, e, f = deskew_matrix(10.0, CROP)
    center = (CROP[0] + CROP[2]) / 2, (CROP[1] + CROP[3]) / 2
    tilted = map_user_point((a, b, c, d, e, f), (center[0] + 1.0, center[1]))
    assert tilted[1] < center[1]
    # The CropBox center stays fixed.
    assert map_user_point((a, b, c, d, e, f), center) == pytest.approx(center)
    # A quarter of the page width from the center moves by width/4 * sin(10 deg) down.
    # The coefficients are quantized to MATRIX_DECIMALS, so the exact rotation holds to
    # ~2e-4 pt at page scale (see test_matrix_is_exactly_the_written_wrapper).
    point = (center[0] + CROP[2] / 4, center[1])
    moved = map_user_point((a, b, c, d, e, f), point)
    assert moved[1] - center[1] == pytest.approx(
        -CROP[2] / 4 * math.sin(math.radians(10)), abs=1e-3
    )
    # The inverse angle undoes the rotation (to the quantization precision).
    a2, b2, c2, d2, e2, f2 = deskew_matrix(-10.0, CROP)
    round_trip = map_user_point((a2, b2, c2, d2, e2, f2), moved)
    assert round_trip == pytest.approx(point, abs=1e-3)


def test_matrix_is_exactly_the_written_wrapper():
    # The matrix is quantized once, at MATRIX_DECIMALS, inside deskew_matrix: the
    # coefficients written into P parse back to exactly the recorded values, so
    # validation, provenance, verification, and quads all use the applied rotation.
    large = (100000.0, 100000.0, 100595.2756, 100841.8898)
    matrix = deskew_matrix(2.5, large)
    tokens = prefix_stream(matrix).split()
    assert tokens[0] == b"q" and tokens[-1] == b"cm"
    written = tuple(float(value) for value in tokens[1:7])
    assert written == matrix
    assert prefix_stream(written) == prefix_stream(matrix)
    # The written rotation is a slightly off-center one at this origin magnitude (the
    # 6-decimal coefficients shift the center by < 0.1 pt): consistent everywhere is
    # the contract, not perfect centeredness.
    center = ((large[0] + large[2]) / 2, (large[1] + large[3]) / 2)
    assert map_user_point(matrix, center) == pytest.approx(center, abs=0.1)


def test_prefix_stream_is_deterministic_and_hashable():
    matrix = deskew_matrix(2.5, CROP)
    stream = prefix_stream(matrix)
    assert stream == prefix_stream(deskew_matrix(2.5, CROP))
    assert stream.startswith(b"q ") and stream.endswith(b" cm\n")
    assert len(stream.split()) == 8  # q, a, b, c, d, e, f, cm
    assert sha256(stream) != sha256(prefix_stream(deskew_matrix(-2.5, CROP)))
    with pytest.raises(ValueError):
        prefix_stream((1.0, 0.0, 0.0, 1.0, float("nan"), 0.0))


def test_format_suffix_degrees():
    assert format_suffix_degrees(-1.25) == "-1.25"
    assert format_suffix_degrees(2.5) == "2.50"
    with pytest.raises(ValueError):
        format_suffix_degrees(0.0)
    with pytest.raises(ValueError):
        format_suffix_degrees(10.01)


def test_margin_pt_inside_and_outside():
    matrix = deskew_matrix(2.5, CROP)
    center = (CROP[0] + CROP[2]) / 2, (CROP[1] + CROP[3]) / 2
    assert margin_pt(matrix, CROP, center) > 0
    assert margin_pt(matrix, CROP, (CROP[2] + 5, center[1])) < 0
    with pytest.raises(ValueError):
        deskew_matrix(2.5, (0.0, 0.0, 0.0, 100.0))


def test_map_page_polygon_round_trips_through_user_space():
    matrix = deskew_matrix(-3.0, CROP)
    media = (10.0, 20.0, 605.2756, 861.8898)
    polygon = ((100.0, 100.0), (200.0, 100.0), (200.0, 120.0), (100.0, 120.0))
    mapped = map_page_polygon(matrix, media, polygon)
    assert len(mapped) == 4
    mx0, _, _, my1 = media
    for (px, py), (x, y) in zip(polygon, mapped, strict=True):
        user = map_user_point(matrix, (mx0 + px, my1 - py))
        assert (user[0] - mx0, my1 - user[1]) == (x, y)


def test_deskew_record_schema():
    from iceshelf_capture.models_batch import DeskewRecord

    with pytest.raises(ValidationError):
        DeskewRecord.model_validate(
            {
                "degrees": -1.25,
                "matrix": (1.0, 0.0, 0.0, 1.0, 0.0, 0.0),
                "prefix_sha256": "0" * 64,
            }
        )
    with pytest.raises(ValidationError):
        DeskewRecord.model_validate(
            {
                "degrees": float("inf"),
                "matrix": (1.0, 0.0, 0.0, 1.0, 0.0, 0.0),
                "prefix_sha256": "0" * 64,
                "suffix_sha256": "0" * 64,
            }
        )
    assert (
        DeskewRecord.model_validate(
            {
                "degrees": -1.25,
                "matrix": (1.0, 0.0, 0.0, 1.0, 0.0, 0.0),
                "prefix_sha256": "0" * 64,
                "suffix_sha256": "0" * 64,
            }
        ).degrees
        == -1.25
    )
