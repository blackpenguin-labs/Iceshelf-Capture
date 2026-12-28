"""The raster that a stored orientation comparison and its lines may name (#85)."""

import pytest

from iceshelf_capture import orientation_comparison as comparison
from iceshelf_capture.errors import IsolationError
from iceshelf_capture.geometry import MAX_SINGLE, single
from iceshelf_capture.recognition_geometry import check_geometry
from tests.test_orientation_comparison import (
    COMPARED,
    CROSSWISE,
    RASTER,
    REVIEW,
    SIDEWAYS,
    UNDECIDED,
    UPSIDE_DOWN,
    evidence,
    line,
    page_items,
    reading,
)

INF = float("inf")


@pytest.mark.parametrize(
    "changes",
    [
        {"crop_box": (0, 0, 0, 200)},
        {"crop_box": (0, 0, 100, 0)},
        {"crop_box": (100, 0, 0, 200)},
        {"crop_box": (0, 0, INF, 200)},
        {"crop_box": (0, -INF, 100, 200)},
        # The visible region lies inside the MediaBox.
        {"media_box": (0, 0, 10, 10)},
        {"media_box": (1, 0, 100, 200)},
        {"media_box": (0, 1, 100, 200)},
        {"media_box": (0, 0, 99, 200)},
        {"media_box": (0, 0, 100, 199)},
        {"media_box": (-INF, 0, 100, 200)},
        {"media_box": (0, 0, 100, INF)},
        # The size follows from the region, its rotation, and the resolution of the profile.
        {"width_px": 140},
        # A raster over the limits is never rendered: one side, then the area.
        {
            "media_box": (0, 0, 12000, 20),
            "crop_box": (0, 0, 12000, 20),
            "width_px": 16667,
            "height_px": 28,
        },
        {
            "media_box": (0, 0, 5400, 5400),
            "crop_box": (0, 0, 5400, 5400),
            "width_px": 7500,
            "height_px": 7500,
        },
        # Coordinates beyond single precision, in which the renderer holds the boxes.
        {"media_box": (0, 0, 1e40, 200)},
        {"media_box": (0, 0, 100.1, 200)},
        {"media_box": (-3.41e38, 0, 100, 200)},
        # Two valid coordinates whose distance is not one.
        {
            "media_box": (-MAX_SINGLE, 0, MAX_SINGLE, 200),
            "crop_box": (-MAX_SINGLE, 0, MAX_SINGLE, 200),
        },
        {"rotation_clockwise": 90},
        {"dpi": 200, "width_px": 278, "height_px": 556},
    ],
)
@pytest.mark.parametrize("empty", [False, True])
def test_a_raster_that_the_renderer_cannot_produce_is_rejected(changes, empty):
    raster = RASTER.model_copy(update=changes)
    page = (
        page_items(evidence(reading(0, 0)), applied=0, review=REVIEW, lines=[])
        if empty
        else page_items()
    )
    items = [each.model_copy(update={"raster": raster}) for each in page]
    with pytest.raises(IsolationError, match="WORKER_PROTOCOL"):
        check_geometry(items, COMPARED)


@pytest.mark.parametrize(
    "raster", [None, RASTER.model_copy(update={"dpi": 200}), RASTER.model_copy(update={"dpi": 50})]
)
def test_the_text_source_and_the_comparison_name_the_same_raster(raster):
    items = page_items()
    items[1] = items[1].model_copy(update={"raster": raster})
    with pytest.raises(IsolationError, match="WORKER_PROTOCOL"):
        check_geometry(items, COMPARED)


def on(raster, page):
    return [each.model_copy(update={"raster": raster}) for each in page]


@pytest.mark.parametrize("turn, found", [(180, UPSIDE_DOWN), (90, SIDEWAYS)])
@pytest.mark.parametrize("edge", [2.0**32, 2.0**48])
def test_a_distant_mediabox_edge_does_not_refuse_an_honest_page(turn, found, edge):
    raster = RASTER.model_copy(update={"media_box": (0, 0, 100, edge)})
    lines = [line(turn, raster=raster)] * 5
    if turn == 90:
        lines.append(line(turn, raster=raster, **CROSSWISE))
    check_geometry(on(raster, page_items(found, applied=turn, lines=lines)), COMPARED)


@pytest.mark.parametrize("media", [(0, 0, 100, 2.0**49), (-(2.0**60), 0, 100, 200)])
def test_page_points_too_coarse_for_pixels_leave_the_page_uncertain(media):
    raster = RASTER.model_copy(update={"media_box": media})
    check_geometry(on(raster, page_items(None, applied=0, review=REVIEW)), COMPARED)
    for page in (
        page_items(),
        page_items(UNDECIDED, applied=0, review=REVIEW),
        page_items(None, applied=0, review=(*REVIEW, comparison.STOPPED)),
    ):
        with pytest.raises(IsolationError, match="WORKER_PROTOCOL"):
            check_geometry(on(raster, page), COMPARED)


@pytest.mark.parametrize("media", [(0, 0, 100, 1e40), (0, 0, 100, INF), (0, 0, 100, 2.0**60 + 1e9)])
def test_an_impossible_raster_does_not_excuse_a_missing_comparison(media):
    raster = RASTER.model_copy(update={"media_box": media})
    for review in (REVIEW, (*REVIEW, comparison.STOPPED)):
        with pytest.raises(IsolationError, match="WORKER_PROTOCOL"):
            check_geometry(on(raster, page_items(None, applied=0, review=review)), COMPARED)


def test_a_sliver_of_a_page_far_from_the_origin_is_not_compared():
    # One pixel is 1e-8 points wide here, less than the step of the page points.
    changes = {"media_box": (-(2.0**30), 0, 100, 200), "crop_box": (0, 0, single(1e-8), 200)}
    raster = RASTER.model_copy(update={**changes, "width_px": 1})
    check_geometry(on(raster, page_items(None, applied=0, review=REVIEW)), COMPARED)
    with pytest.raises(IsolationError, match="WORKER_PROTOCOL"):
        check_geometry(on(raster, page_items(UNDECIDED, applied=0, review=REVIEW)), COMPARED)


@pytest.mark.parametrize("review", [REVIEW, (*REVIEW, comparison.STOPPED)])
@pytest.mark.parametrize("moved", ["page", "line"])
def test_the_lines_of_an_uncertain_page_name_its_raster(review, moved):
    far = RASTER.model_copy(update={"media_box": (0, 0, 100, 2.0**60)})
    items = page_items(None, applied=0, review=review)
    if moved == "page":  # far away only where a comparison would have been due
        items[:2] = on(far, items[:2])
    else:
        items[-1:] = on(far, items[-1:])
    with pytest.raises(IsolationError, match="WORKER_PROTOCOL"):
        check_geometry(items, COMPARED)
