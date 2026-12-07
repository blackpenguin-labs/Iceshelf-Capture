"""The batch wire contract is bounded and revalidated inside the native worker."""

import pytest
from batch_helpers import make_input, make_plan
from pydantic import ValidationError

from iceshelf_capture import limits
from iceshelf_capture.errors import IsolationError
from iceshelf_capture.pdf_io import inspect_pdf
from iceshelf_capture.worker_protocol import WorkerRequest
from iceshelf_capture.worker_runner import run_worker, staged_batch_job


@pytest.mark.parametrize("fault", ["inventory", "digest"])
def test_worker_rechecks_before_writing(tmp_path, fault):
    path = make_input(tmp_path / "a.pdf", "A")
    plan = make_plan([path], [[(1, 1, 0, False)], [(1, 2, 0, False)]])
    inventory = inspect_pdf(path)
    if fault == "digest":
        plan = plan.model_copy(update={"plan_digest": "0" * 64})
    else:
        page = inventory.pages[0].model_copy(update={"rotation_clockwise": 90})
        inventory = inventory.model_copy(update={"pages": (page, inventory.pages[1])})
    with staged_batch_job([path.read_bytes()], 2) as (sources, outputs):
        request = WorkerRequest(
            operation="transform_batch",
            input_path=str(sources[0]),
            input_paths=tuple(map(str, sources)),
            output_paths=tuple(map(str, outputs)),
            batch_plan=plan,
            expected_inventories=(inventory,),
        )
        with pytest.raises(IsolationError, match="INPUT_REJECTED"):
            run_worker(request, mode=limits.DEFAULT_MODE, limits=limits.DEFAULT_LIMITS)
        assert [path.read_bytes() for path in outputs] == [b"", b""]


@pytest.mark.parametrize(
    "updates",
    [
        {"input_paths": ()},
        {"expected_inventories": ()},
        {"output_paths": ()},
        {"output_paths": ("out.pdf", "out.pdf")},
        {"output_paths": ("input.pdf", "out.pdf")},
        {"input_path": "other.pdf"},
        {"operation": "inventory"},
        {"operation": "transform"},
    ],
)
def test_malformed_batch_requests_rejected(tmp_path, updates):
    path = make_input(tmp_path / "a.pdf", "A")
    plan = make_plan([path], [[(1, 1, 0, False)], [(1, 2, 0, False)]])
    request = WorkerRequest(
        operation="transform_batch",
        input_path="input.pdf",
        input_paths=("input.pdf",),
        output_paths=("out-1.pdf", "out-2.pdf"),
        batch_plan=plan,
        expected_inventories=(inspect_pdf(path),),
    )
    with pytest.raises(ValidationError):
        WorkerRequest.model_validate_json(request.model_copy(update=updates).model_dump_json())
