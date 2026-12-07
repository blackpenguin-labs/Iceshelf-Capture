"""Batch rejection and interrupted publication must never expose COMPLETE."""

import os
from dataclasses import replace

import pytest
from batch_helpers import make_input, make_plan
from typer.testing import CliRunner

from iceshelf_capture import batch_execution, limits
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.cli import app
from iceshelf_capture.core import create_plan
from iceshelf_capture.errors import CaptureError, IsolationError


@pytest.mark.parametrize("fault", ["count", "order", "digest", "edited"])
def test_reject_before_directory_creation(tmp_path, fault):
    paths = [make_input(tmp_path / "a.pdf", "A"), make_input(tmp_path / "b.pdf", "B")]
    plan = make_plan(
        paths, [[(1, 1, 0, False), (2, 1, 0, False)]], ((1, 2, "omit"), (2, 2, "omit"))
    )
    if fault == "count":
        paths.pop()
    elif fault == "order":
        paths.reverse()
    elif fault == "digest":
        plan = plan.model_copy(update={"plan_digest": "0" * 64})
    else:
        edited = plan.outputs[0].pages[0].model_copy(update={"delta_clockwise": 90})
        output = plan.outputs[0].model_copy(update={"pages": (edited, plan.outputs[0].pages[1])})
        plan = plan.model_copy(update={"outputs": (output,)})
    out = tmp_path / "out"
    with pytest.raises(CaptureError):
        apply_batch_plan(plan, paths, out)
    assert not out.exists()


def test_verification_mismatch(tmp_path, monkeypatch):
    a = make_input(tmp_path / "a.pdf", "A")
    plan = make_plan([a], [[(1, 1, 0, False)], [(1, 2, 0, False)]])
    original = batch_execution.run_worker
    calls = []

    def mismatch(request, **kwargs):
        response = original(request, **kwargs)
        calls.append(request.operation)
        if request.operation == "verify_batch":
            second = response.result.outputs[1]
            page = second.inventory.pages[0].model_copy(update={"rotation_clockwise": 90})
            second = second.model_copy(
                update={"inventory": second.inventory.model_copy(update={"pages": (page,)})}
            )
            return response.model_copy(
                update={
                    "result": response.result.model_copy(
                        update={"outputs": (response.result.outputs[0], second)}
                    )
                }
            )
        return response

    monkeypatch.setattr(batch_execution, "run_worker", mismatch)
    out = tmp_path / "out"
    with pytest.raises(IsolationError, match="OUTPUT_INVALID"):
        apply_batch_plan(plan, [a], out)
    assert not (out / "COMPLETE").exists()
    assert not (out / "result-1.pdf").exists()
    assert calls == ["transform_batch", "verify_batch"]


def test_partial_publication_preserves_existing_target(tmp_path, monkeypatch):
    a = make_input(tmp_path / "a.pdf", "A")
    original_bytes = a.read_bytes()
    plan = make_plan([a], [[(1, 1, 0, False)], [(1, 2, 0, False)]])
    link = os.link
    out = tmp_path / "out"

    def inject_collision(source, target, **kwargs):
        if target == out / "result-2.pdf":
            # A target appearing between reservation and publication must not be replaced.
            target.symlink_to(a)
        return link(source, target, **kwargs)

    monkeypatch.setattr("iceshelf_capture.resume.os.link", inject_collision)
    with pytest.raises(FileExistsError):
        apply_batch_plan(plan, [a], out)
    assert (out / "result-1.pdf").is_file()
    assert (out / "result-2.pdf").is_symlink()
    assert a.read_bytes() == original_bytes
    assert not (out / "manifest.json").exists()
    assert not (out / "COMPLETE").exists()


def test_existing_directory_is_untouched(tmp_path):
    a = make_input(tmp_path / "a.pdf", "A")
    plan = make_plan([a], [[(1, 1, 0, False), (1, 2, 0, False)]])
    out = tmp_path / "out"
    out.mkdir()
    sentinel = out / "result-1.pdf"
    sentinel.write_bytes(b"existing")
    with pytest.raises(FileExistsError):
        apply_batch_plan(plan, [a], out)
    assert sentinel.read_bytes() == b"existing"
    assert set(out.iterdir()) == {sentinel}


def test_overall_deadline_leaves_no_receipt(tmp_path, monkeypatch):
    a = make_input(tmp_path / "a.pdf", "A")
    plan = make_plan([a], [[(1, 1, 0, False), (1, 2, 0, False)]])
    monkeypatch.setattr(
        limits, "DEFAULT_LIMITS", replace(limits.DEFAULT_LIMITS, wall_seconds_per_apply=0)
    )
    out = tmp_path / "out"
    with pytest.raises(IsolationError, match="WORKER_TIMEOUT"):
        apply_batch_plan(plan, [a], out)
    assert not (out / "COMPLETE").exists()


@pytest.mark.parametrize("version", [1, 2, 3])
def test_cli_input_count_errors(tmp_path, source, version):
    if version == 3:
        plan = make_plan(
            [source, source], [[(k, page, 0, False) for k in (1, 2) for page in (1, 2, 3)]]
        )
        paths = [source]
        message = "The number of inputs differs from the plan."
    else:
        plan = create_plan(source, ((1, 90),), order=(3, 2, 1) if version == 2 else None)
        paths = [source, source]
        message = "plan/1 and plan/2 require exactly one --input."
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(plan.model_dump_json())
    out = tmp_path / "out"
    args = ["apply", str(plan_file), "--output-dir", str(out), "--isolation", "limits-only"]
    for path in paths:
        args.extend(["--input", str(path)])
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 1
    assert f"Error: {message}" in result.output
    assert not out.exists()
