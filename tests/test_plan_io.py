"""parse_plan, plan_source_hashes, and parse_layout: bounded, discriminated, leak-free."""

import json

import pytest
from batch_helpers import make_input
from test_planning_service import layout_for

from iceshelf_capture.batch_compose import (
    MAX_LAYOUT_BYTES,
    create_batch_plan,
    load_layout,
    parse_layout,
)
from iceshelf_capture.core import parse_plan, plan_source_hashes
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.models import Plan, PlanV2
from iceshelf_capture.models_batch import Layout, LayoutV2, PlanV3, PlanV4
from iceshelf_capture.pdf_io import inspect_pdf
from iceshelf_capture.plan_io import MAX_PLAN_BYTES
from iceshelf_capture.planning import create_plan

SECRET = "SECRET-CONTENT-7f3a"


@pytest.fixture
def second(tmp_path):
    return make_input(tmp_path / "second.pdf", "B", count=2)


@pytest.fixture
def plans(source, second):
    inputs = [source, second]
    return {
        "plan/1": create_plan(source, ((2, 90),)),
        "plan/2": create_plan(source, order=(3, 1), exclusions=((2, "blank"),)),
        "plan/3": create_batch_plan(
            inputs, layout_for([["2:1", "1:2@90", "1:1", "1:3", "2:2"]], [])
        ),
        # layout/2 without any angle needs no deskew worker but still yields a plan/4.
        "plan/4": create_batch_plan(
            [source], layout_for([["1:1", "1:2", "1:3@90"]], [], version=2)
        ),
    }


@pytest.mark.parametrize(
    ("schema", "model"),
    [("plan/1", Plan), ("plan/2", PlanV2), ("plan/3", PlanV3), ("plan/4", PlanV4)],
)
def test_parse_plan_round_trips(plans, schema, model):
    plan = plans[schema]
    assert type(plan) is model
    parsed = parse_plan(plan.model_dump_json().encode())
    assert parsed == plan
    assert type(parsed) is model


def test_plan_source_hashes(source, second, plans):
    hashes = [inspect_pdf(source).source.sha256]
    assert plan_source_hashes(plans["plan/1"]) == tuple(hashes)
    assert plan_source_hashes(plans["plan/2"]) == tuple(hashes)
    assert plan_source_hashes(plans["plan/4"]) == tuple(hashes)
    assert plan_source_hashes(plans["plan/3"]) == (hashes[0], inspect_pdf(second).source.sha256)


def test_plan_source_hashes_keep_input_order(source, second):
    plan = create_batch_plan(
        [second, source], layout_for([["1:1", "1:2", "2:1", "2:2", "2:3"]], [])
    )
    assert plan_source_hashes(plan) == (
        inspect_pdf(second).source.sha256,
        inspect_pdf(source).source.sha256,
    )
    assert plan_source_hashes(plan) != tuple(reversed(plan_source_hashes(plan)))


@pytest.mark.parametrize("schema", ["plan/1", "plan/2", "plan/3", "plan/4"])
def test_tampered_digest_is_rejected(plans, schema):
    value = plans[schema].model_dump(mode="json")
    value["plan_digest"] = "0" * 64
    with pytest.raises(CaptureError) as excinfo:
        parse_plan(json.dumps(value).encode())
    assert str(excinfo.value) == "Plan digest mismatch. Create a new plan after editing it."


@pytest.mark.parametrize("schema", ["plan/1", "plan/2", "plan/3", "plan/4"])
def test_edited_content_with_stale_digest_is_rejected(plans, schema):
    value = plans[schema].model_dump(mode="json")
    if schema in {"plan/1", "plan/2"}:
        value["source"]["page_count"] += 1
    else:
        value["inputs"][0]["source"]["page_count"] += 1
    with pytest.raises(CaptureError, match="digest mismatch"):
        parse_plan(json.dumps(value).encode())


def test_wrong_schema_is_rejected_without_content(plans):
    value = plans["plan/3"].model_dump(mode="json")
    value["schema_version"] = "plan/9"
    value["note"] = SECRET
    with pytest.raises(CaptureError) as excinfo:
        parse_plan(json.dumps(value).encode())
    assert str(excinfo.value) == "Invalid plan file (schema plan/1 to plan/5)."
    assert SECRET not in str(excinfo.value)
    assert excinfo.value.__cause__ is None


def test_unknown_field_and_wrong_types_are_rejected_without_content(plans):
    value = plans["plan/1"].model_dump(mode="json")
    value["source"]["sha256"] = SECRET
    with pytest.raises(CaptureError) as excinfo:
        parse_plan(json.dumps(value).encode())
    assert SECRET not in str(excinfo.value)
    assert "Invalid plan file" in str(excinfo.value)


@pytest.mark.parametrize(
    "data",
    [b"", b"not json " + SECRET.encode(), b"\xff\xfe\x00" + SECRET.encode(), b"[1, 2]", b"null"],
)
def test_garbage_is_rejected_without_leaking(data):
    with pytest.raises(CaptureError) as excinfo:
        parse_plan(data)
    assert str(excinfo.value) == "Invalid plan file (schema plan/1 to plan/5)."
    assert SECRET not in str(excinfo.value)


def test_oversized_plan_is_rejected_before_parsing():
    with pytest.raises(CaptureError, match="Plan exceeds 8388608 bytes"):
        parse_plan(b" " * (MAX_PLAN_BYTES + 1))
    assert MAX_PLAN_BYTES == 8 * 1024 * 1024


def test_parse_layout_union_and_errors(source):
    first = parse_layout(b'{"schema_version":"layout/1","outputs":[{"pages":["1:1"]}]}')
    assert type(first) is Layout
    second = parse_layout(b'{"schema_version":"layout/2","outputs":[{"pages":["1:1~1.5"]}]}')
    assert type(second) is LayoutV2
    for data in (b"{}", b"garbage", b'{"schema_version":"layout/3","outputs":[]}'):
        with pytest.raises(CaptureError) as excinfo:
            parse_layout(data)
        assert str(excinfo.value) == "Invalid layout file (schema layout/1 or layout/2)."


def test_parse_layout_limit_and_load_layout_agree(tmp_path):
    body = b'{"schema_version":"layout/1","outputs":[{"pages":["1:1"]}]}'
    padded = body + b" " * (MAX_LAYOUT_BYTES - len(body))
    assert type(parse_layout(padded)) is Layout
    too_big = padded + b" "
    with pytest.raises(CaptureError, match="Layout exceeds 1048576 bytes"):
        parse_layout(too_big)
    path = tmp_path / "layout.json"
    path.write_bytes(padded)
    assert load_layout(path) == parse_layout(padded)
    path.write_bytes(too_big + b"x" * 10)
    with pytest.raises(CaptureError, match="Layout exceeds 1048576 bytes"):
        load_layout(path)
