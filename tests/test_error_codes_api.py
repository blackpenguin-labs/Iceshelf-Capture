"""Stable codes of the supported Python operations, case by case (#187).

Every case states what the caller did, the code it gets, and that neither the sources nor an
existing run changed. The codes come from ``error_report``, the function a host maps from.
"""

import hashlib
import json
from dataclasses import replace
from pathlib import Path

import pikepdf
import pytest
from batch_helpers import make_input, make_plan
from feature_helpers import make_feature_pdf
from pydantic import ValidationError
from resume_helpers import cli, setup_run

from iceshelf_capture import execution, journal, limits, textlayer_planning, worker_runner
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.core import (
    CaptureError,
    apply_plan,
    check_plan,
    create_plan,
    inspect_pdf,
    parse_plan,
)
from iceshelf_capture.diagnostics import error_report
from iceshelf_capture.errors import IsolationError
from iceshelf_capture.status import run_status

MARKER = "private-worker-marker"


def tree(root: Path) -> dict[str, str]:
    """Every file below ``root`` with its hash: proof that a rejection changed nothing."""
    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def failure(call):
    """The error/1 report of a call that must fail, with the exception for type checks."""
    with pytest.raises(Exception) as caught:  # noqa: PT011 - the report names the kind
        call()
    return error_report(caught.value), caught.value


def other_pdf(path: Path) -> Path:
    return make_input(path, "OTHER", count=3)


def test_a_changed_source_is_plan_stale_and_reserves_nothing(source, tmp_path):
    plan = create_plan(source, ((2, 90),))
    other_pdf(tmp_path / "other.pdf").replace(source)
    before = tree(tmp_path)
    for call in (
        lambda: apply_plan(plan, source, tmp_path / "out"),
        lambda: check_plan(plan, [inspect_pdf(source)]),
    ):
        report, error = failure(call)
        assert (report.code, report.action) == ("PLAN_STALE", "correct")
        assert isinstance(error, CaptureError)
    assert tree(tmp_path) == before
    assert not (tmp_path / "out").exists()


def test_a_changed_batch_input_is_named_by_its_number(tmp_path):
    paths = [make_input(tmp_path / "a.pdf", "A"), make_input(tmp_path / "b.pdf", "B")]
    plan = make_plan(
        paths, [[(1, 1, 0, False), (1, 2, 0, False), (2, 1, 0, False), (2, 2, 0, False)]]
    )
    make_input(tmp_path / "b.pdf.new", "CHANGED").replace(paths[1])
    report, _ = failure(lambda: apply_batch_plan(plan, paths, tmp_path / "out"))
    assert (report.code, report.context) == ("PLAN_STALE", {"input": 2})
    report, _ = failure(lambda: apply_batch_plan(plan, paths[:1], tmp_path / "out"))
    assert report.code == "PLAN_STALE"
    assert not (tmp_path / "out").exists()


def test_an_edited_or_malformed_plan_is_plan_invalid(source, tmp_path):
    plan = create_plan(source, ((2, 90),))
    edited = json.loads(plan.model_dump_json())
    edited["operations"][0]["delta_clockwise"] = 180
    for data in (json.dumps(edited).encode(), b'{"schema_version": "plan/1"}', b"not json"):
        report, error = failure(lambda data=data: parse_plan(data))
        assert (report.code, report.action) == ("PLAN_INVALID", "correct")
        assert isinstance(error, CaptureError)
    tampered = plan.model_copy(update={"plan_digest": "0" * 64})
    report, _ = failure(lambda: apply_plan(tampered, source, tmp_path / "out"))
    assert report.code == "PLAN_INVALID"
    assert not (tmp_path / "out").exists()


def test_an_invalid_plan_model_is_plan_invalid_and_stays_a_validation_error(source, tmp_path):
    """A model built around validation fails revalidation with pydantic's own exception;
    existing catches keep working and the report agrees with the one for a plan file."""
    single = create_plan(source, ((2, 90),))
    paths = [make_input(tmp_path / "a.pdf", "A")]
    batch = make_plan(paths, [[(1, 1, 0, False), (1, 2, 0, False)]])
    for plan, inventories in ((single, [inspect_pdf(source)]), (batch, [inspect_pdf(paths[0])])):
        broken = plan.model_copy(update={"plan_digest": "not a digest"})
        report, error = failure(lambda broken=broken, inv=inventories: check_plan(broken, inv))
        assert isinstance(error, ValidationError) and isinstance(error, ValueError)
        assert (report.code, report.action) == ("PLAN_INVALID", "correct")
        assert report.context["total"] == 1 and "not a digest" not in report.model_dump_json()


def test_a_mapping_that_loses_a_page_is_plan_invalid_despite_a_valid_digest(tmp_path):
    paths = [make_input(tmp_path / "a.pdf", "A")]
    plan = make_plan(paths, [[(1, 1, 0, False)]])  # page 2 is neither used nor excluded
    assert parse_plan(plan.model_dump_json().encode()) == plan
    report, _ = failure(lambda: apply_batch_plan(plan, paths, tmp_path / "out"))
    assert report.code == "PLAN_INVALID"
    assert not (tmp_path / "out").exists()


def test_an_unacceptable_source_is_input_rejected(source, tmp_path):
    locked = tmp_path / "locked.pdf"
    with pikepdf.open(source) as pdf:
        pdf.save(locked, encryption=pikepdf.Encryption(owner="owner", user="user"))
    empty = tmp_path / "empty.pdf"
    empty.write_bytes(b"")
    garbage = tmp_path / "garbage.pdf"
    garbage.write_bytes(b"%PDF-1.7 not a document")
    for path in (locked, empty, garbage, tmp_path):
        report, error = failure(lambda path=path: inspect_pdf(path))
        assert (report.code, report.action) == ("INPUT_REJECTED", "correct"), path.name
        assert isinstance(error, CaptureError)


def test_a_pdf_feature_that_cannot_be_kept_is_unsupported_feature(tmp_path):
    path = make_feature_pdf(tmp_path / "portfolio.pdf", "portfolio")
    report, _ = failure(lambda: create_plan(path, ((1, 90),)))
    assert (report.code, report.action) == ("UNSUPPORTED_FEATURE", "correct")


def test_a_missing_source_is_an_io_error_without_its_path(tmp_path):
    report, error = failure(lambda: inspect_pdf(tmp_path / "private-client.pdf"))
    assert (report.code, report.action, report.context) == (
        "IO_ERROR",
        "operator",
        {"errno": "ENOENT"},
    )
    assert isinstance(error, FileNotFoundError)
    assert "private-client" not in report.model_dump_json()


@pytest.mark.parametrize("schema", [1, 3])
def test_a_second_apply_on_a_complete_run_changes_nothing(tmp_path, schema):
    paths, plan_path, out, _ = setup_run(tmp_path, schema)
    plan = parse_plan(plan_path.read_bytes())

    def apply(resume):
        if schema == 3:
            return apply_batch_plan(plan, paths, out, resume=resume)
        return apply_plan(plan, paths[0], out, resume=resume)

    apply(False)
    before = tree(tmp_path)
    report, error = failure(lambda: apply(False))
    assert (report.code, report.action) == ("OUTPUT_EXISTS", "recover")
    assert isinstance(error, FileExistsError)  # the exception type did not change
    report, error = failure(lambda: apply(True))
    assert (report.code, report.action) == ("RUN_COMPLETE", "recover")
    assert isinstance(error, CaptureError)
    assert tree(tmp_path) == before
    assert run_status(out).state == "complete"


def damage_receipt(out: Path) -> None:
    (out / "COMPLETE").unlink()


def damage_manifest(out: Path) -> None:
    data = bytearray((out / "manifest.json").read_bytes())
    data[len(data) // 2] ^= 0xFF
    (out / "manifest.json").write_bytes(bytes(data))


@pytest.mark.parametrize("damage", [damage_receipt, damage_manifest])
def test_a_recorded_completion_without_valid_evidence_is_blocked_not_complete(tmp_path, damage):
    """RUN_COMPLETE sends a host to the receipt, so it needs a run that status verifies."""
    paths, plan_path, out, _ = setup_run(tmp_path, 3)
    plan = parse_plan(plan_path.read_bytes())
    apply_batch_plan(plan, paths, out)
    damage(out)
    before = tree(out)
    assert run_status(out).state == "blocked"
    report, error = failure(lambda: apply_batch_plan(plan, paths, out, resume=True))
    assert (report.code, report.action) == ("RUN_BLOCKED", "operator")
    assert str(error) == "Resume blocked: the run is already complete."  # unchanged text
    assert tree(out) == before


def test_the_text_layer_tells_a_damaged_source_run_from_an_unfinished_one(tmp_path):
    paths, plan_path, out, _ = setup_run(tmp_path, 3)
    assert cli(paths, plan_path, out, fault="after-published-result-1.pdf").returncode != 0
    report, _ = failure(lambda: textlayer_planning.source_run(out))
    assert (report.code, report.action) == ("REJECTED", "correct")  # finish the run first
    apply_batch_plan(parse_plan(plan_path.read_bytes()), paths, out, resume=True)
    damage_manifest(out)
    report, _ = failure(lambda: textlayer_planning.source_run(out))
    assert (report.code, report.action) == ("RUN_BLOCKED", "operator")


def interrupted(tmp_path):
    """A plan/3 run killed after its first output was published."""
    paths, plan_path, out, _ = setup_run(tmp_path, 3)
    assert cli(paths, plan_path, out, fault="after-published-result-1.pdf").returncode != 0
    assert run_status(out).state == "resumable"
    return paths, parse_plan(plan_path.read_bytes()), out


def test_resume_with_another_plan_is_a_mismatch_and_the_run_stays_resumable(tmp_path):
    paths, plan, out = interrupted(tmp_path)
    other = make_plan(
        paths, [[(1, 1, 0, False), (1, 2, 0, False), (2, 1, 0, False), (2, 2, 0, False)]]
    )
    before = tree(out)
    report, _ = failure(lambda: apply_batch_plan(other, paths, out, resume=True))
    assert (report.code, report.action) == ("RESUME_MISMATCH", "recover")
    assert tree(out) == before
    assert run_status(out).state == "resumable"
    apply_batch_plan(plan, paths, out, resume=True)
    assert run_status(out).state == "complete"


def test_a_run_changed_from_outside_is_blocked_for_the_operator(tmp_path):
    paths, plan, out = interrupted(tmp_path)
    (out / "foreign.txt").write_text("not an artifact")
    before = tree(out)
    report, _ = failure(lambda: apply_batch_plan(plan, paths, out, resume=True))
    assert (report.code, report.action) == ("RUN_BLOCKED", "operator")
    assert tree(out) == before
    assert run_status(out).state == "blocked"


def test_a_run_held_by_another_writer_is_busy(tmp_path):
    paths, plan, out = interrupted(tmp_path)
    before = tree(out)
    with journal.writer_lock(out):
        report, _ = failure(lambda: apply_batch_plan(plan, paths, out, resume=True))
    assert (report.code, report.action) == ("RUN_BUSY", "recover")
    assert tree(out) == before
    assert run_status(out).state == "resumable"


def test_resume_without_a_run_is_blocked(tmp_path):
    paths, plan_path, out, _ = setup_run(tmp_path, 3)
    plan = parse_plan(plan_path.read_bytes())
    report, _ = failure(lambda: apply_batch_plan(plan, paths, out, resume=True))
    assert report.code == "RUN_BLOCKED"
    assert not out.exists()


def inject(monkeypatch, operation):
    """Make every worker of this test run the fault ``operation`` instead of its request.

    The strict sandbox clears the environment that authorizes fault operations, so these
    cases name ``limits-only``; the classification under test is the parent's in both modes.
    """
    real = worker_runner.run_worker

    def run(request, **kwargs):
        return real(
            request.model_copy(update={"test_operation": operation}),
            allow_test_operations=True,
            **kwargs,
        )

    monkeypatch.setattr(worker_runner, "run_worker", run)
    monkeypatch.setattr(execution, "run_worker", run)


@pytest.mark.parametrize(
    "operation,context",
    [
        ("crash", {}),
        ("internal_error", {"worker": "internal_error"}),
        ("os_error", {"worker": "os_error"}),
    ],
)
def test_a_failed_worker_says_whether_it_died_or_reported_the_failure(
    source, monkeypatch, operation, context
):
    """#185 was an internal error that read like a native crash; the context tells them apart."""
    original = source.read_bytes()
    inject(monkeypatch, operation)
    report, error = failure(lambda: inspect_pdf(source, isolation="limits-only"))
    assert isinstance(error, IsolationError)
    assert (report.code, report.action, report.context) == ("WORKER_CRASH", "operator", context)
    assert MARKER not in report.model_dump_json() and MARKER not in str(error)
    assert source.read_bytes() == original


def test_a_worker_timeout_during_apply_leaves_no_result(source, tmp_path, monkeypatch):
    plan = create_plan(source, ((2, 90),), isolation="limits-only")
    original = source.read_bytes()
    monkeypatch.setattr(
        limits, "DEFAULT_LIMITS", replace(limits.DEFAULT_LIMITS, wall_seconds_per_apply=0.05)
    )
    inject(monkeypatch, "sleep")
    report, _ = failure(lambda: apply_plan(plan, source, tmp_path / "out", isolation="limits-only"))
    assert (report.code, report.action) == ("WORKER_TIMEOUT", "correct")
    assert source.read_bytes() == original
    assert not (tmp_path / "out" / "COMPLETE").exists()
