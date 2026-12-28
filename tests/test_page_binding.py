"""Every record of a page names its one raster and the turn in which OCR read it (#89)."""

import pytest

from iceshelf_capture import orientation_comparison as comparison
from iceshelf_capture.errors import CaptureError, IsolationError
from iceshelf_capture.geometry import MAX_SINGLE, expected_size, raster_side, renderable, single
from iceshelf_capture.models import SourcePage
from iceshelf_capture.models_observation import ObservationSet, SkewComparison, TextSource
from iceshelf_capture.native_raster import page_geometry
from iceshelf_capture.recognition import check_stored_comparison, plan_jobs
from iceshelf_capture.recognition_geometry import check_geometry
from iceshelf_capture.skew_comparison import NO_LINES
from tests.test_orientation_comparison import (
    COMPARED,
    RASTER,
    REVIEW,
    UPSIDE_DOWN,
    item,
    line,
    page_items,
    profile,
)

TURNED = RASTER.model_copy(update={"rotation_clockwise": 180})
SKEW = {
    "skew_degrees": 2.0,
    "skew_comparison": SkewComparison(
        layout_degrees=2.0, profile_degrees=2.0, distinctness=20.0, rival=0.1
    ),
}
CERTAIN = (180, 12.0)


def with_skew(page, raster=RASTER):
    return [*page, item("skew", **SKEW).model_copy(update={"raster": raster})]


def stored(items):
    return ObservationSet(
        operation="recognize", source_sha256="b" * 64, pages=(1,), observations=tuple(items)
    )


def policies(**geometry):
    """The profile without the comparison option, and with it."""
    return tuple(
        each.model_copy(update={"dpi": RASTER.dpi})
        for each in (profile(**geometry), profile(ocr_comparison=COMPARED.geometry.ocr_comparison))
    )


PLAIN, _ = policies()


def refused(items, policy):
    with pytest.raises(IsolationError, match="WORKER_PROTOCOL"):
        check_geometry(items, policy)
    with pytest.raises(CaptureError, match="evidence contradicts"):
        check_stored_comparison(stored(items), 1, policy)


def with_skew_rule(policy):
    geometry = policy.geometry.model_copy(update={"skew": True})
    return policy.model_copy(update={"geometry": geometry})


@pytest.mark.parametrize(
    "page, policy",
    [
        (page_items(None, osd=CERTAIN), PLAIN),
        (page_items(None, osd=CERTAIN), COMPARED),
        (page_items(UPSIDE_DOWN), COMPARED),
        (page_items(None, applied=0, review=REVIEW), PLAIN),
    ],
    ids=["certain", "certain-with-option", "compared", "uncertain"],
)
def test_a_skew_names_the_raster_of_its_page(page, policy):
    policy = with_skew_rule(policy)
    if page[0].review:
        reason = "Orientation unknown; skew not measured"
        honest = [*page, item("skew", review=(reason,))]
        other = [*page, honest[-1].model_copy(update={"raster": TURNED})]
    else:
        honest, other = with_skew(page), with_skew(page, TURNED)
    check_geometry(honest, policy)
    check_stored_comparison(stored(honest), 1, policy)
    refused(other, policy)


PAGES = {
    "certain": ((180, 12.0), (), 180),
    "uncertain": ((180, 3.0), REVIEW, 0),
    "stopped": ((180, 3.0), (*REVIEW, comparison.STOPPED), 0),
}


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
@pytest.mark.parametrize("name", PAGES)
def test_ocr_lines_show_the_applied_turn(name, rotation):
    osd, review, applied = PAGES[name]
    size = (278, 139) if rotation in (90, 270) else (139, 278)
    raster = RASTER.model_copy(
        update={"rotation_clockwise": rotation, "width_px": size[0], "height_px": size[1]}
    )
    policy = COMPARED if name == "stopped" else PLAIN
    for turn in (0, 90, 180, 270):
        page = page_items(
            None,
            osd=osd,
            review=review,
            applied=applied,
            lines=[line(turn, raster=raster), line(applied, raster=raster)],
        )
        page = [each.model_copy(update={"raster": raster}) for each in page]
        if turn == applied:
            check_geometry(page, policy)
            check_stored_comparison(stored(page), 1, policy)
        else:
            refused(page, policy)


@pytest.mark.parametrize("turn", [90, 180, 270])
def test_every_certain_turn_is_accepted(turn):
    page = page_items(None, osd=(turn, 12.0), applied=turn)
    check_geometry(page, PLAIN)
    check_stored_comparison(stored(page), 1, PLAIN)


@pytest.mark.parametrize(
    "location",
    [
        line(180).location[:3],
        tuple(line(180).location[i] for i in (0, 3, 2, 1)),  # mirrored
        ((float("nan"), 1.0), *line(180).location[1:]),
    ],
    ids=["three-corners", "mirrored", "nan"],
)
def test_a_line_without_a_direction_is_refused(location):
    odd = line(180).model_copy(update={"location": location})
    refused(page_items(None, osd=CERTAIN, lines=[line(180), odd]), PLAIN)


def test_a_flat_line_and_coarse_page_points_prove_no_direction():
    flat = line(180, box=(10, 20, 10, 20))
    check_geometry(page_items(None, osd=CERTAIN, lines=[flat]), PLAIN)
    raster = RASTER.model_copy(update={"media_box": (0, 0, 100, 2.0**60)})
    page = page_items(None, osd=CERTAIN, lines=[line(180, raster=raster)])
    check_geometry([each.model_copy(update={"raster": raster}) for each in page], PLAIN)


def test_a_size_beyond_single_precision_is_infinite_on_every_python():
    assert single(2 * MAX_SINGLE) == float("inf")
    assert single(-2 * MAX_SINGLE) == float("-inf")
    assert single(MAX_SINGLE) == MAX_SINGLE
    with pytest.raises(OverflowError):
        expected_size((-MAX_SINGLE, 0.0, MAX_SINGLE, 1.0), 0, 1e-38)


def test_a_box_wider_than_single_precision_is_refused_at_any_resolution():
    width = 2 * MAX_SINGLE
    dpi = 72 * 99.5 / width
    box = (-MAX_SINGLE, 0, MAX_SINGLE, MAX_SINGLE)
    raster = RASTER.model_copy(
        update={"media_box": box, "crop_box": box, "dpi": dpi, "width_px": 100, "height_px": 50}
    )
    assert not renderable(raster)
    half = raster.model_copy(
        update={"media_box": (0, *box[1:]), "crop_box": (0, *box[1:]), "width_px": 50}
    )
    assert renderable(half)


def test_a_size_beyond_single_precision_never_becomes_a_number():
    wide = (-MAX_SINGLE, 0.0, MAX_SINGLE, 100.0)
    for dpi in (5e-324, 72.0, 1200.0):  # the smallest one scales by zero
        with pytest.raises(OverflowError):
            expected_size(wide, 0, dpi)
    with pytest.raises(OverflowError):
        raster_side(4 * MAX_SINGLE, 8 * MAX_SINGLE, 1.0)
    raster = RASTER.model_copy(update={"media_box": wide, "crop_box": wide, "dpi": 5e-324})
    page = page_items(None, osd=CERTAIN)
    refused([page[0].model_copy(update={"raster": raster}), *page[1:]], PLAIN)


NO_RENDER = {
    "too-wide": {
        "media_box": (-MAX_SINGLE, 0.0, MAX_SINGLE, 100.0),
        "crop_box": (-MAX_SINGLE, 0.0, MAX_SINGLE, 100.0),
        "dpi": 1e-38,
    },
    "nan": {"media_box": (float("nan"), 0.0, 100.0, 200.0)},
    "empty": {"crop_box": (0.0, 0.0, 0.0, 200.0)},
    "other-size": {"width_px": RASTER.width_px + 2},
    "region-elsewhere": {"media_box": (1e30, 0.0, 1.1e30, 200.0)},
    "region-larger": {"media_box": (0.0, 0.0, 50.0, 200.0)},
    "too-large": {
        "media_box": (0.0, 0.0, 1000.0, 100.0),
        "crop_box": (0.0, 0.0, 1000.0, 100.0),
        "dpi": 1200.0,
        "width_px": 16667,
        "height_px": 1667,
    },
}


@pytest.mark.parametrize("change", NO_RENDER.values(), ids=NO_RENDER)
def test_a_raster_that_no_version_rendered_is_refused(change):
    raster = RASTER.model_copy(update=change)
    for page in (page_items(None, osd=CERTAIN), page_items(None, osd=CERTAIN, lines=[])):
        refused([each.model_copy(update={"raster": raster}) for each in page], PLAIN)


def test_a_size_that_an_earlier_version_rounded_otherwise_still_shows_the_turn():
    raster = RASTER.model_copy(update={"width_px": RASTER.width_px + 1})
    assert not renderable(raster)

    def page(turn):
        items = page_items(None, osd=CERTAIN, lines=[line(turn, raster=raster)])
        return [each.model_copy(update={"raster": raster}) for each in items]

    check_geometry(page(180), PLAIN)
    check_stored_comparison(stored(page(180)), 1, PLAIN)
    refused(page(0), PLAIN)


def changed(kind, **fields):
    page = with_skew(page_items(None, osd=CERTAIN))
    return [each.model_copy(update=fields) if each.kind == kind else each for each in page]


TURNS = {
    "other-turn": changed("orientation", orientation_degrees=0),
    "unknown-turn": changed("orientation", orientation_confidence=3.0, review=REVIEW),
    "known-turn-with-a-reason": changed("orientation", review=(comparison.STOPPED,)),
    "unknown-turn-without-a-reason": page_items(None, applied=0),
    "two-orientations": [*changed("skew"), changed("skew")[0]],
    "two-text-sources": [*changed("skew"), changed("skew")[1]],
}


@pytest.mark.parametrize("page", TURNS.values(), ids=TURNS)
def test_the_applied_turn_is_the_one_that_the_orientation_proves(page):
    refused(page, with_skew_rule(PLAIN))


def test_a_skew_without_measurements_needs_a_known_orientation():
    page = page_items(None, applied=0, review=REVIEW)
    old = item("skew", skew_degrees=2.0)  # as versions before #88 stored it
    check_stored_comparison(stored([*page_items(None, osd=CERTAIN), old]), 1, with_skew_rule(PLAIN))
    refused([*page, old], with_skew_rule(PLAIN))


def test_a_page_too_wide_to_measure_gets_its_own_job():
    wide = (-MAX_SINGLE, 0.0, MAX_SINGLE, 100.0)
    pages = tuple(
        SourcePage(page_id=str(number), page_number=number, media_box=box, rotation_clockwise=0)
        for number, box in enumerate(((0, 0, 100, 100), wide, (0, 0, 100, 100)), 1)
    )
    assert plan_jobs(pages, 72.0) == ((1,), (2,), (3,))


def test_a_page_too_wide_to_render_reaches_the_pixel_limit():
    class Page:
        def get_rotation(self):
            return 0

    wide = (-MAX_SINGLE, 0.0, MAX_SINGLE, 100.0)
    with pytest.raises(IsolationError, match="RESOURCE_LIMIT"):
        page_geometry(Page(), 72.0, (wide, wide))


@pytest.mark.parametrize("kind", ["orientation", "skew", "text_source", "ocr_text"])
def test_a_record_without_its_raster_is_refused(kind):
    page = with_skew(page_items(None, osd=CERTAIN))
    policy = with_skew_rule(PLAIN)
    check_stored_comparison(stored(page), 1, policy)
    bare = [
        each.model_copy(update={"raster": None}) if each.kind == kind else each for each in page
    ]
    refused(bare, policy)


def test_a_page_whose_records_all_lack_a_raster_holds_no_measurement():
    page = with_skew(page_items(None, osd=CERTAIN))
    refused([each.model_copy(update={"raster": None}) for each in page], with_skew_rule(PLAIN))


def test_the_records_survive_a_round_trip_through_json():
    page = with_skew(page_items(None, osd=CERTAIN))
    again = ObservationSet.model_validate_json(stored(page).model_dump_json())
    check_stored_comparison(again, 1, with_skew_rule(PLAIN))


def test_a_measurement_without_an_angle_needs_its_raster():
    nothing = SkewComparison(layout_degrees=None, profile_degrees=0, distinctness=0, rival=1)
    page = item("skew", skew_comparison=nothing, review=(NO_LINES,))
    policy = with_skew_rule(profile(orientation=False)).model_copy(update={"dpi": RASTER.dpi})
    check_stored_comparison(stored([page]), 1, policy)
    refused([page.model_copy(update={"raster": None})], policy)


INCOMPLETE = TextSource(
    page_class=None,
    character_count=None,
    image_coverage=None,
    decision="ocr",
    status="incomplete",
)


def stopped_page(source=None, **orientation):
    """A page as the parent records it after a worker limit, with one record changed."""
    code = ("WORKER_TIMEOUT",)
    blank = {"raster": None}
    return [
        item("orientation", review=code).model_copy(update={**blank, **orientation}),
        item("skew", review=code).model_copy(update=blank),
        item("text_source", text_source=INCOMPLETE, review=code).model_copy(
            update={**blank, **(source or {})}
        ),
    ]


def test_a_page_that_the_limits_stopped_holds_no_measurement():
    policy = with_skew_rule(PLAIN)
    check_geometry(stopped_page(), policy)
    check_stored_comparison(stored(stopped_page()), 1, policy)
    turned = {"orientation_degrees": 180, "orientation_confidence": 12.0}
    applied = {"text_source": INCOMPLETE.model_copy(update={"orientation_applied": 180})}
    rendered = [
        each.model_copy(update={"raster": RASTER}) for each in stopped_page(applied, **turned)
    ]
    counted = TextSource(
        page_class="scanned",
        character_count=0,
        image_coverage=1.0,
        decision="ocr",
        status="incomplete",
    )
    for page in (
        rendered,
        stopped_page(applied, **turned),
        stopped_page(applied),
        stopped_page(orientation_confidence=12.0),
        stopped_page(raster=RASTER),
        stopped_page({"text_source": counted}),
        [each.model_copy(update={"raster": RASTER}) for each in stopped_page()],
        [*stopped_page(), line(0)],
    ):
        refused(page, policy)


def test_lines_without_a_text_source_show_the_proven_turn():
    page = page_items(None, osd=CERTAIN)
    assert page.pop(1).kind == "text_source"
    check_stored_comparison(stored(page), 1, PLAIN)
    refused([page[0], line(0)], PLAIN)
