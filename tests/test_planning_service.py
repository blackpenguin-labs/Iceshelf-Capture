"""PDF-free planning functions must agree exactly with their path-based wrappers."""

import json

import pytest
from batch_helpers import make_input

import iceshelf_capture.core as core
from iceshelf_capture.batch_compose import batch_plan_from_inventories, create_batch_plan
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.models import Plan, PlanV2
from iceshelf_capture.models_batch import Layout, LayoutV2, PlanV3
from iceshelf_capture.pdf_io import inspect_pdf
from iceshelf_capture.planning import create_plan, plan_from_inventory, validate_plan


@pytest.mark.parametrize(
    ("rotations", "kwargs", "schema"),
    [
        (((2, 90),), {}, Plan),
        (((1, 270), (3, 180)), {}, Plan),
        ((), {"order": (3, 1, 2)}, PlanV2),
        (((2, 90),), {"order": (2, 1), "exclusions": ((3, "  blank  "),)}, PlanV2),
        ((), {"exclusions": ((2, "duplicate scan"),)}, PlanV2),
        ((), {"exclusions": ()}, PlanV2),
    ],
)
def test_plan_from_inventory_equals_create_plan(source, rotations, kwargs, schema):
    inventory = inspect_pdf(source)
    from_path = create_plan(source, rotations, **kwargs)
    from_inventory = plan_from_inventory(inventory, rotations, **kwargs)
    assert isinstance(from_inventory, schema)
    assert from_inventory == from_path
    assert from_inventory.model_dump_json() == from_path.model_dump_json()
    assert from_inventory.plan_digest == from_path.plan_digest
    validate_plan(from_inventory, inventory)


@pytest.mark.parametrize(
    ("rotations", "kwargs", "message"),
    [
        (((0, 90),), {}, "Page 0 does not exist (page numbers start at 1)."),
        (((4, 90),), {}, "Page 4 does not exist (page numbers start at 1)."),
        (((True, 90),), {}, "Page True does not exist (page numbers start at 1)."),
        (((2, 45),), {}, "Rotation must be 90, 180 or 270 degrees clockwise."),
        (((2, -90),), {}, "Rotation must be 90, 180 or 270 degrees clockwise."),
        (((2, True),), {}, "Rotation must be 90, 180 or 270 degrees clockwise."),
        (((2, 90), (2, 180)), {}, "Page 2 has more than one rotation operation."),
        ((), {}, "A plan requires at least one explicit rotation."),
        ((), {"order": (1, 9)}, "Page 9 does not exist (page numbers start at 1)."),
        ((), {"exclusions": ((7, "x"),)}, "Page 7 does not exist (page numbers start at 1)."),
    ],
)
def test_same_errors_as_create_plan(source, rotations, kwargs, message):
    inventory = inspect_pdf(source)
    with pytest.raises(CaptureError) as from_path:
        create_plan(source, rotations, **kwargs)
    with pytest.raises(CaptureError) as from_inventory:
        plan_from_inventory(inventory, rotations, **kwargs)
    assert str(from_inventory.value) == str(from_path.value) == message


@pytest.mark.parametrize(
    "kwargs",
    [{"order": (1, 1, 2)}, {"order": (1, 2)}, {"order": (1, 2, 3), "exclusions": ((1, "dup"),)}],
)
def test_validation_errors_match_create_plan(source, kwargs):
    inventory = inspect_pdf(source)
    with pytest.raises(CaptureError) as from_path:
        create_plan(source, **kwargs)
    with pytest.raises(CaptureError) as from_inventory:
        plan_from_inventory(inventory, **kwargs)
    assert str(from_inventory.value) == str(from_path.value)


def layout_for(pages, exclusions=(), version=1):
    return (Layout if version == 1 else LayoutV2).model_validate_json(
        json.dumps(
            {
                "schema_version": f"layout/{version}",
                "outputs": [{"pages": output} for output in pages],
                "exclusions": exclusions,
            }
        )
    )


@pytest.fixture
def second(tmp_path):
    return make_input(tmp_path / "second.pdf", "B", count=2)


@pytest.mark.parametrize(
    ("pages", "exclusions"),
    [
        (
            [["1:1", "2:1", "2:2@90"]],
            [{"page": "1:2", "reason": "blank"}, {"page": "1:3", "reason": "x"}],
        ),
        ([["2:2@90", "1:3", "2:1"], ["1:1", "2:2@270+copy"]], [{"page": "1:2", "reason": " r "}]),
    ],
)
def test_batch_plan_from_inventories_equals_create_batch_plan(source, second, pages, exclusions):
    layout = layout_for(pages, exclusions)
    inventories = [inspect_pdf(source), inspect_pdf(second)]
    from_path = create_batch_plan([source, second], layout)
    from_inventories = batch_plan_from_inventories(inventories, layout)
    assert isinstance(from_inventories, PlanV3)
    assert from_inventories == from_path
    assert from_inventories.model_dump_json() == from_path.model_dump_json()
    # Each input is bound to exactly its inventory's source snapshot.
    assert [item.source for item in from_inventories.inputs] == [i.source for i in inventories]


@pytest.mark.parametrize(
    ("pages", "exclusions"),
    [
        ([["3:1"]], []),
        ([["1:9"]], []),
        ([["1:1", "1:1"]], []),
        ([["1:1"]], [{"page": "2:7", "reason": "x"}]),
        ([["1:1", "1:2"]], []),
    ],
)
def test_batch_errors_match_create_batch_plan(source, second, pages, exclusions):
    layout = layout_for(pages, exclusions)
    with pytest.raises(CaptureError) as from_path:
        create_batch_plan([source, second], layout)
    with pytest.raises(CaptureError) as from_inventories:
        batch_plan_from_inventories([inspect_pdf(source), inspect_pdf(second)], layout)
    assert str(from_inventories.value) == str(from_path.value)


def test_batch_inventory_count_is_bounded(source):
    layout = layout_for([["1:1"]])
    with pytest.raises(CaptureError, match="between 1 and 32 input PDFs"):
        batch_plan_from_inventories([], layout)
    with pytest.raises(CaptureError, match="between 1 and 32 input PDFs"):
        batch_plan_from_inventories([inspect_pdf(source)] * 33, layout)


def test_layout_v2_is_rejected_by_the_pure_function(source):
    layout = layout_for([["1:1~1.5", "1:2", "1:3"]], version=2)
    with pytest.raises(CaptureError) as excinfo:
        batch_plan_from_inventories([inspect_pdf(source)], layout)
    assert str(excinfo.value) == (
        "layout/2 (deskew) needs the isolated deskew check; "
        "only layout/1 can be planned from inventories."
    )
    # Even without any angle, a layout/2 never yields a plan here.
    plain = layout_for([["1:1", "1:2", "1:3"]], version=2)
    with pytest.raises(CaptureError, match="layout/2"):
        batch_plan_from_inventories([inspect_pdf(source)], plain)


def test_core_exports_the_shared_functions():
    names = {
        "plan_from_inventory",
        "batch_plan_from_inventories",
        "parse_layout",
        "parse_plan",
        "plan_source_hashes",
    }
    assert names <= set(core.__all__)
    assert list(core.__all__) == sorted(core.__all__)
    assert all(callable(getattr(core, name)) for name in names)
    assert core.plan_from_inventory is plan_from_inventory
