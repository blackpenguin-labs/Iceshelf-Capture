"""Unit tests for plan/3 validation: input binding, accounting, copies, and limits."""

import json

import pytest
from pydantic import ValidationError

import iceshelf_capture.batch_planning as batch_planning
from iceshelf_capture.batch_planning import (
    digest_batch_plan,
    page_instance_id,
    validate_batch_plan,
)
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.models import Inventory, SourceDocument, SourcePage
from iceshelf_capture.models_batch import (
    ExcludeInstance,
    InputDocument,
    Layout,
    Occurrence,
    OutputDocument,
    PlanV3,
)


def inventory(marker: str, pages: int, rotation: int = 0) -> Inventory:
    digest = marker * 64
    return Inventory(
        source=SourceDocument(sha256=digest, size_bytes=100, page_count=pages),
        pages=tuple(
            SourcePage(
                page_id=f"sha256:{digest}:page:{number}",
                page_number=number,
                media_box=(0.0, 0.0, 300.0, 400.0),
                rotation_clockwise=rotation,
            )
            for number in range(1, pages + 1)
        ),
    )


# Identical bytes given twice: two distinct input instances with the same source hash.
INVENTORIES = (inventory("a", 2), inventory("a", 2))


def resign(draft: PlanV3, **overrides) -> PlanV3:
    draft = draft.model_copy(update=overrides)
    return draft.model_copy(update={"plan_digest": digest_batch_plan(draft)})


def plan(outputs, exclusions=(), inventories=INVENTORIES) -> PlanV3:
    draft = PlanV3(
        inputs=tuple(
            InputDocument(input_id=f"input-{number}", source=item.source)
            for number, item in enumerate(inventories, 1)
        ),
        outputs=tuple(
            OutputDocument(
                output_id=f"output-{j}",
                file_name=f"result-{j}.pdf",
                pages=tuple(
                    Occurrence(
                        occurrence_id=f"output-{j}:page:{n}",
                        output_page_number=n,
                        source_page_id=source,
                        is_copy=is_copy,
                        delta_clockwise=delta,
                    )
                    for n, (source, is_copy, delta) in enumerate(pages, 1)
                ),
            )
            for j, pages in enumerate(outputs, 1)
        ),
        exclusions=tuple(
            ExcludeInstance(source_page_id=source, reason="blank") for source in exclusions
        ),
        plan_digest="0" * 64,
    )
    return resign(draft)


A1, A2, B1, B2 = "input-1:page:1", "input-1:page:2", "input-2:page:1", "input-2:page:2"
VALID = ([[(A1, False, 0), (B1, False, 90)], [(A2, False, 0), (A1, True, 180)]], (B2,))


def test_valid_plan_resolves_instances_copies_and_rotations():
    resolved = validate_batch_plan(plan(*VALID), INVENTORIES)
    flat = [
        (item.input_index, item.source.page_number, item.rotation_after, item.occurrence.is_copy)
        for output in resolved
        for item in output
    ]
    assert flat == [(0, 1, 0, False), (1, 1, 90, False), (0, 2, 0, False), (0, 1, 180, True)]
    assert page_instance_id(2, 1) == B1


@pytest.mark.parametrize(
    ("outputs", "exclusions", "message"),
    [
        ([[(A1, False, 0), (A2, False, 0), (B1, False, 0)]], (), "must be used"),
        ([[(A1, False, 0), (A1, False, 0), (A2, False, 0), (B1, False, 0)]], (B2,), "copy"),
        ([[(A1, True, 0), (A2, False, 0), (B1, False, 0)]], (B2,), "copy"),
        ([[(A1, False, 0), (A2, False, 0), (B1, False, 0), (B2, False, 0)]], (A1,), "both"),
        ([[(A1, False, 0), (A2, False, 0), (B1, False, 0)]], (B2, B2), "twice"),
        (
            [[(A1, False, 0), (A2, False, 0), (B1, False, 0), ("input-3:page:1", False, 0)]],
            (B2,),
            "unknown",
        ),
        (
            [[(A1, False, 0), (A2, False, 0), (B1, False, 0), ("input-2:page:9", False, 0)]],
            (B2,),
            "unknown",
        ),
    ],
)
def test_invalid_accounting_is_rejected(outputs, exclusions, message):
    with pytest.raises(CaptureError, match=message):
        validate_batch_plan(plan(outputs, exclusions), INVENTORIES)


def test_input_binding_count_order_and_digest():
    good = plan(*VALID)
    with pytest.raises(CaptureError, match="number of inputs"):
        validate_batch_plan(good, INVENTORIES[:1])
    swapped = (inventory("b", 2), INVENTORIES[0])
    with pytest.raises(CaptureError, match="Input 1 differs"):
        validate_batch_plan(good, swapped)
    edited = good.model_copy(update={"exclusions": ()})
    with pytest.raises(CaptureError, match="digest"):
        validate_batch_plan(edited, INVENTORIES)


@pytest.mark.parametrize(
    "overrides",
    [
        {"outputs": None},  # replaced below with a misnumbered output
        {"inputs": None},  # replaced below with a misnumbered input
    ],
)
def test_misnumbered_ids_are_rejected(overrides):
    good = plan(*VALID)
    if "outputs" in overrides:
        output = good.outputs[1].model_copy(update={"output_id": "output-3"})
        bad = resign(good, outputs=(good.outputs[0], output))
    else:
        first = good.inputs[0].model_copy(update={"input_id": "input-2"})
        bad = resign(good, inputs=(first, good.inputs[1]))
    with pytest.raises(CaptureError, match="numbered"):
        validate_batch_plan(bad, INVENTORIES)


def test_non_contiguous_occurrences_are_rejected():
    good = plan(*VALID)
    page = good.outputs[0].pages[1].model_copy(update={"output_page_number": 3})
    output = good.outputs[0].model_copy(update={"pages": (good.outputs[0].pages[0], page)})
    with pytest.raises(CaptureError, match="contiguous"):
        validate_batch_plan(resign(good, outputs=(output, good.outputs[1])), INVENTORIES)


@pytest.mark.parametrize(
    ("limit", "value", "message"),
    [
        ("MAX_INPUTS", 1, "between 1 and 1 input PDFs"),
        ("MAX_TOTAL_INPUT_BYTES", 199, "Batch inputs exceed 268435456 bytes"),
        ("MAX_PLAN_PAGES", 3, "Batch inputs exceed 3 pages in total"),
        ("MAX_OUTPUTS", 1, "A plan may produce at most 1 outputs"),
    ],
)
def test_batch_limits(monkeypatch, limit, value, message):
    monkeypatch.setattr(batch_planning, limit, value)
    with pytest.raises(CaptureError, match=message):
        validate_batch_plan(plan(*VALID), INVENTORIES)


def test_output_page_limit_is_independent(monkeypatch):
    monkeypatch.setattr(batch_planning, "MAX_PLAN_PAGES", 4)
    outputs, exclusions = VALID
    outputs = [list(pages) for pages in outputs]
    outputs[1].append((A1, True, 0))
    with pytest.raises(CaptureError, match="A plan may produce at most 4 output pages"):
        validate_batch_plan(plan(outputs, exclusions), INVENTORIES)


def test_actual_output_count_limit():
    outputs = [[(A1, number > 0, 0)] for number in range(101)]
    with pytest.raises(CaptureError, match="A plan may produce at most 100 outputs"):
        validate_batch_plan(plan(outputs, (A2, B1, B2)), INVENTORIES)


def test_schema_rejects_malformed_ids_and_layout_refs():
    with pytest.raises(ValidationError):
        Occurrence(occurrence_id="output-1:page:1", output_page_number=1, source_page_id="x")
    with pytest.raises(ValidationError):
        Layout.model_validate_json(
            json.dumps({"schema_version": "layout/1", "outputs": [{"pages": ["1:0"]}]})
        )
    with pytest.raises(ValidationError):
        Layout.model_validate_json(json.dumps({"schema_version": "layout/1", "outputs": []}))
    layout = Layout.model_validate_json(
        json.dumps(
            {
                "schema_version": "layout/1",
                "outputs": [{"pages": ["1:1", "1:2@90", "1:1@180+copy"]}],
                "exclusions": [{"page": "2:1", "reason": "blank"}],
            }
        )
    )
    assert layout.outputs[0].pages[2] == "1:1@180+copy"
