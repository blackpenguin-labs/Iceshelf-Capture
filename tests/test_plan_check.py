"""check_plan, inventory consistency, input types, and the PDF-free import of core."""

import subprocess
import sys

import pytest
from batch_helpers import make_input
from test_planning_service import layout_for

from iceshelf_capture.batch_compose import (
    batch_plan_from_inventories,
    create_batch_plan,
    parse_layout,
)
from iceshelf_capture.batch_planning import digest_batch_plan
from iceshelf_capture.core import check_plan, parse_plan
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.pdf_io import inspect_pdf
from iceshelf_capture.planning import create_plan, digest_plan, plan_from_inventory

LAYOUT = layout_for([["1:1", "1:2", "1:3", "2:1", "2:2"]], [])


@pytest.fixture
def second(tmp_path):
    return make_input(tmp_path / "second.pdf", "B", count=2)


def broken(inventory, how):
    if how == "count":
        return inventory.model_copy(update={"pages": inventory.pages[:-1]})
    swapped = (inventory.pages[1], inventory.pages[0], *inventory.pages[2:])
    return inventory.model_copy(update={"pages": swapped})


def test_check_plan_accepts_valid_plans(source, second):
    inventory, other = inspect_pdf(source), inspect_pdf(second)
    one = create_plan(source, ((2, 90),))
    two = create_plan(source, order=(3, 1), exclusions=((2, "blank"),))
    three = create_batch_plan([source, second], LAYOUT)
    assert check_plan(parse_plan(one.model_dump_json().encode()), [inventory]) is None
    assert check_plan(parse_plan(two.model_dump_json().encode()), [inventory]) is None
    assert check_plan(parse_plan(three.model_dump_json().encode()), [inventory, other]) is None


def test_check_plan_accepts_plan_4(source):
    plan = create_batch_plan([source], layout_for([["1:1", "1:2", "1:3@90"]], [], version=2))
    assert plan.schema_version == "plan/4"
    check_plan(plan, [inspect_pdf(source)])


def test_check_plan_rejects_redigested_plan_that_drops_a_page(source, second):
    inventory = inspect_pdf(source)
    two = create_plan(source, order=(3, 1), exclusions=((2, "blank"),))
    edited = two.model_copy(update={"exclusions": ()})
    edited = edited.model_copy(update={"plan_digest": digest_plan(edited)})
    parsed = parse_plan(edited.model_dump_json().encode())  # structurally fine
    with pytest.raises(CaptureError, match="Every source page must appear"):
        check_plan(parsed, [inventory])
    three = create_batch_plan(
        [source, second],
        layout_for([["1:1", "1:2", "2:1", "2:2"]], [{"page": "1:3", "reason": "x"}]),
    )
    edited3 = three.model_copy(update={"exclusions": ()})
    edited3 = edited3.model_copy(update={"plan_digest": digest_batch_plan(edited3)})
    parsed3 = parse_plan(edited3.model_dump_json().encode())
    with pytest.raises(CaptureError, match="used or have an explicit exclusion"):
        check_plan(parsed3, [inventory, inspect_pdf(second)])


def test_check_plan_rejects_changed_source_and_wrong_counts(source, second):
    inventory, other = inspect_pdf(source), inspect_pdf(second)
    one = create_plan(source, ((2, 90),))
    with pytest.raises(CaptureError, match="exactly one inventory"):
        check_plan(one, [])
    with pytest.raises(CaptureError, match="exactly one inventory"):
        check_plan(one, [inventory, other])
    with pytest.raises(CaptureError, match="differs from the plan's source snapshot"):
        check_plan(one, [other])
    three = create_batch_plan([source, second], LAYOUT)
    with pytest.raises(CaptureError, match="number of inputs differs"):
        check_plan(three, [inventory])
    with pytest.raises(CaptureError, match="Input 1 differs"):
        check_plan(three, [other, inventory])


@pytest.mark.parametrize("how", ["count", "order"])
def test_inconsistent_inventory_is_rejected_by_all_entry_points(source, second, how):
    message = "Inventory is inconsistent"
    bad = broken(inspect_pdf(source), how)
    good = inspect_pdf(second)
    with pytest.raises(CaptureError, match=message):
        plan_from_inventory(bad, ((1, 90),))
    with pytest.raises(CaptureError, match=message):
        batch_plan_from_inventories([bad, good], LAYOUT)
    with pytest.raises(CaptureError, match=message):
        batch_plan_from_inventories([good, bad], LAYOUT)
    one = create_plan(source, ((2, 90),))
    with pytest.raises(CaptureError, match=message):
        check_plan(one, [bad])
    three = create_batch_plan([source, second], LAYOUT)
    with pytest.raises(CaptureError, match=message):
        check_plan(three, [bad, good])


def test_text_input_is_rejected_and_buffers_are_accepted(source):
    plan = create_plan(source, ((2, 90),))
    text = plan.model_dump_json()
    with pytest.raises(CaptureError, match="Plan must be given as bytes"):
        parse_plan(text)  # type: ignore[arg-type]
    assert parse_plan(bytearray(text.encode())) == plan
    assert parse_plan(memoryview(text.encode())) == plan
    layout = '{"schema_version":"layout/1","outputs":[{"pages":["1:1"]}]}'
    with pytest.raises(CaptureError, match="Layout must be given as bytes"):
        parse_layout(layout)  # type: ignore[arg-type]
    assert parse_layout(bytearray(layout.encode())).schema_version == "layout/1"
    assert parse_layout(memoryview(layout.encode())).schema_version == "layout/1"


def test_core_import_loads_no_native_pdf_library():
    code = (
        "import sys, iceshelf_capture.core\n"
        "names = ('pikepdf', 'pypdfium2', 'PIL', 'numpy', 'cv2', 'zxingcpp', 'pytesseract')\n"
        "loaded = sorted(m for m in sys.modules if m.split('.')[0] in names)\n"
        "assert not loaded, loaded\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True, capture_output=True, text=True)
