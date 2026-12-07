import json

import pytest

from corpus.generate import clean_text_pages
from corpus.labels import CorpusPage
from iceshelf_capture import batch_planning
from iceshelf_capture.batch_compose import create_batch_plan, load_layout
from iceshelf_capture.batch_planning import digest_batch_plan
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.models_batch import Layout, PlanV3


def layout_for(pages, exclusions=()):
    return Layout.model_validate_json(
        json.dumps(
            {
                "schema_version": "layout/1",
                "outputs": [{"pages": output} for output in pages],
                "exclusions": exclusions,
            }
        )
    )


@pytest.fixture
def distinct_pdf(tmp_path):
    path = tmp_path / "batch-a.pdf"
    path.write_bytes(
        clean_text_pages(
            [
                CorpusPage(
                    page_number=number,
                    text=f"BATCH A PAGE {number}",
                    rotation_clockwise=0,
                    disposition="keep",
                )
                for number in range(1, 3)
            ]
        )
    )
    return path


def test_compose_two_inputs(source, distinct_pdf):
    layout = layout_for(
        [["2:2@90", "1:3", "2:1"], ["1:1", "2:2@270+copy"]],
        [{"page": "1:2", "reason": "  unwanted cover  "}],
    )
    plan = create_batch_plan([source, distinct_pdf], layout)
    assert plan.schema_version == "plan/3"
    assert [item.input_id for item in plan.inputs] == ["input-1", "input-2"]
    assert [item.source.page_count for item in plan.inputs] == [3, 2]
    assert plan.inputs[0].source.sha256 != plan.inputs[1].source.sha256
    assert [item.output_id for item in plan.outputs] == ["output-1", "output-2"]
    assert [item.file_name for item in plan.outputs] == ["result-1.pdf", "result-2.pdf"]
    assert [page.model_dump() for page in plan.outputs[0].pages] == [
        {
            "occurrence_id": f"output-1:page:{number}",
            "output_page_number": number,
            "source_page_id": source_id,
            "delta_clockwise": delta,
            "is_copy": False,
        }
        for number, source_id, delta in [
            (1, "input-2:page:2", 90),
            (2, "input-1:page:3", 0),
            (3, "input-2:page:1", 0),
        ]
    ]
    copy = plan.outputs[1].pages[1]
    assert copy.occurrence_id == "output-2:page:2"
    assert copy.source_page_id == "input-2:page:2"
    assert copy.delta_clockwise == 270
    assert copy.is_copy
    assert plan.exclusions[0].source_page_id == "input-1:page:2"
    assert plan.exclusions[0].reason == "unwanted cover"
    assert plan.plan_digest == digest_batch_plan(plan)
    assert PlanV3.model_validate_json(plan.model_dump_json()) == plan
    assert create_batch_plan([source, distinct_pdf], layout) == plan


def test_same_bytes_are_distinct_instances(source):
    plan = create_batch_plan(
        [source, source],
        layout_for([[f"{k}:{p}" for k in (1, 2) for p in (1, 2, 3)]]),
    )
    assert plan.inputs[0].source == plan.inputs[1].source
    assert plan.inputs[0].input_id != plan.inputs[1].input_id
    assert len({page.source_page_id for page in plan.outputs[0].pages}) == 6


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (b"{", "Invalid layout file"),
        (b"\xff", "Invalid layout file"),
        (b"{}", "Invalid layout file"),
        (b'{"schema_version":"layout/1","outputs":[]}', "Invalid layout file"),
        (
            b'{"schema_version":"layout/1","outputs":[{"pages":["1:1@0"]}]}',
            "Invalid layout file",
        ),
        (
            b'{"schema_version":"layout/1","outputs":[{"pages":["1:1"]}],"extra":1}',
            "Invalid layout file",
        ),
        (b" " * (1024 * 1024 + 1), "1 MiB maximum"),
    ],
)
def test_invalid_layout(tmp_path, data, message):
    path = tmp_path / "layout.json"
    path.write_bytes(data)
    with pytest.raises(CaptureError, match=message):
        load_layout(path)


def test_load_layout(tmp_path):
    layout = layout_for([["1:1@180", "1:2", "1:3"]])
    path = tmp_path / "layout.json"
    path.write_text(layout.model_dump_json())
    assert load_layout(path) == layout


@pytest.mark.parametrize(
    ("pages", "exclusions", "message"),
    [
        ([["2:1"]], [], "input 2 does not exist"),
        ([["1:4"]], [], "page 4 does not exist in input 1"),
        ([["1:1"]], [{"page": "2:1", "reason": "unused"}], "input 2 does not exist"),
        ([["1:1"]], [{"page": "1:4", "reason": "unused"}], "page 4 does not exist"),
        ([["1:1", "1:2"]], [], "Every source page instance must be used"),
        ([["1:1", "1:2", "1:3", "1:1"]], [], "must be marked as copy"),
        ([["1:1+copy", "1:2", "1:3"]], [], "must be marked as copy"),
        (
            [["1:1", "1:2", "1:3"]],
            [{"page": "1:1", "reason": "unused"}],
            "both used and excluded",
        ),
    ],
)
def test_invalid_assignments(source, pages, exclusions, message):
    with pytest.raises(CaptureError, match=message):
        create_batch_plan([source], layout_for(pages, exclusions))


def test_batch_input_limit(source, monkeypatch):
    monkeypatch.setattr(batch_planning, "MAX_INPUTS", 1)
    with pytest.raises(CaptureError, match="between 1 and 1 input PDFs"):
        create_batch_plan([source, source], layout_for([["1:1"]]))


def test_empty_batch():
    with pytest.raises(CaptureError, match="between 1 and 32 input PDFs"):
        create_batch_plan([], layout_for([["1:1"]]))
