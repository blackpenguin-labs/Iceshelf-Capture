"""Deskew verification request limits: the combined source-plus-derivative maximum (#12).

deskew_verify sends every composition source plus every derivative output in one
request. The worker request path cap is the combined maximum (MAX_INPUTS plus
MAX_OUTPUTS), each operation still bounds its own count, and Apply preflights the
request (shape and bytes) before reserving the run directory, so a legal batch with
one input and 100 outputs verifies instead of crashing.
"""

from deskew_fixtures import SKEW, center_block, tiny_page

from iceshelf_capture.batch_compose import create_batch_plan
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.batch_planning import MAX_INPUTS, MAX_OUTPUTS
from iceshelf_capture.models import SourceDocument
from iceshelf_capture.models_batch import (
    InputDocument,
    LayoutOutputV2,
    LayoutV2,
    OccurrenceV4,
    OutputDocumentV4,
    PlanV4,
)
from iceshelf_capture.status import run_status
from iceshelf_capture.worker_protocol import WorkerRequest


def combined_maximum_request() -> WorkerRequest:
    """A deskew_verify request for the largest legal plan/4: 32 inputs, 100 outputs."""
    plan = PlanV4(
        schema_version="plan/4",
        inputs=tuple(
            InputDocument(
                input_id=f"input-{number}",
                source=SourceDocument(sha256="0" * 64, size_bytes=1, page_count=1),
            )
            for number in range(1, MAX_INPUTS + 1)
        ),
        outputs=tuple(
            OutputDocumentV4(
                output_id=f"output-{number}",
                file_name=f"result-{number}.pdf",
                pages=(
                    OccurrenceV4(
                        occurrence_id=f"output-{number}:page:1",
                        output_page_number=1,
                        source_page_id="input-1:page:1",
                        is_copy=number != 1,
                        deskew_degrees=SKEW if number == 1 else 0.0,
                    ),
                ),
            )
            for number in range(1, MAX_OUTPUTS + 1)
        ),
        exclusions=(),
        plan_digest="0" * 64,
    )
    return WorkerRequest(
        operation="deskew_verify",
        input_path="/job/input-1.pdf",
        input_paths=tuple(
            f"/job/input-{number}.pdf" for number in range(1, MAX_INPUTS + MAX_OUTPUTS + 1)
        ),
        batch_plan=plan,
    )


def test_deskew_verify_accepts_the_combined_path_maximum():
    request = combined_maximum_request()
    assert len(request.input_paths) == MAX_INPUTS + MAX_OUTPUTS == 132


def test_apply_verifies_one_hundred_outputs_with_one_deskew(tmp_path):
    # One tiny scanned page, deskewed once and copied into 99 plain single-page
    # outputs: deskew_verify runs with 1 + 100 = 101 request paths.
    source = tmp_path / "tiny.pdf"
    source.write_bytes(tiny_page(lambda image: center_block(image, size=20)))
    layout = LayoutV2(
        schema_version="layout/2",
        outputs=(
            LayoutOutputV2(pages=(f"1:1~{SKEW:.2f}",)),
            *(LayoutOutputV2(pages=("1:1+copy",)) for _ in range(MAX_OUTPUTS - 1)),
        ),
    )
    plan = create_batch_plan([source], layout)
    assert plan.schema_version == "plan/4"
    out = tmp_path / "run"
    manifest = apply_batch_plan(plan, [source], out)
    assert manifest.schema_version == "manifest/4"
    assert len(manifest.outputs) == MAX_OUTPUTS
    assert sum(page.deskew is not None for output in manifest.outputs for page in output.pages) == 1
    assert run_status(out).state == "complete"
