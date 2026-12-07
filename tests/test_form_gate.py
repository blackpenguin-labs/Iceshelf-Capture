"""The form gate: check_features admits readable forms, the planner fires at every call site."""

import shutil

import pytest

from iceshelf_capture.batch_compose import (
    _plan_from_inventories,
    batch_plan_from_inventories,
    create_batch_plan,
    parse_layout,
)
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.execution import apply_plan
from iceshelf_capture.feature_policy import check_features
from iceshelf_capture.journal import Started, append_record
from iceshelf_capture.models import SourceDocument
from iceshelf_capture.models_features import DocumentFeatures
from iceshelf_capture.pdf_io import inspect_pdf
from iceshelf_capture.planning import create_plan, plan_from_inventory
from tests.form_helpers import blank, sample_form, save

SOURCE = SourceDocument(sha256="a" * 64, size_bytes=10, page_count=1)


def features(version="features/3", **extra):
    return DocumentFeatures(schema_version=version, source=SOURCE, **extra)


def layout(*outputs, version="layout/1"):
    items = ",".join('{"pages":[' + ",".join(f'"{p}"' for p in o) + "]}" for o in outputs)
    return parse_layout(f'{{"schema_version":"{version}","outputs":[{items}]}}'.encode())


@pytest.fixture
def form(tmp_path):
    return save(sample_form(blank()), tmp_path / "form.pdf")


def test_policy_admits_readable_forms():
    check_features(features(acroform=True), rewrite_only=False)
    for version in ("features/1", "features/2"):
        # Older evidence carries no form digests, so its forms cannot be composed.
        with pytest.raises(CaptureError, match=r"form fields\. See"):
            check_features(features(version, acroform=True), rewrite_only=False)
    problem = features(acroform=True, form_problem="invalid_or_unbounded")
    with pytest.raises(CaptureError, match=r"form fields \(malformed, ambiguous, or beyond"):
        check_features(problem, rewrite_only=False)
    check_features(problem, rewrite_only=True)
    for extra, label in (
        ({"xfa": True}, "XFA"),
        ({"signatures": True}, "digital signature"),
        ({"portfolio": True}, "portfolio"),
    ):
        for rewrite_only in (False, True):
            if rewrite_only and label == "XFA":
                continue
            with pytest.raises(CaptureError, match=label):
                check_features(features(acroform=True, **extra), rewrite_only=rewrite_only)


def test_plan_2_creation_and_apply(form, tmp_path):
    create_plan(form, order=(3, 2, 1))  # a readable, unsplit form passes the gate
    with pytest.raises(CaptureError, match="cannot be split") as created:
        create_plan(form, exclusions=((2, "blank"),))
    plan = plan_from_inventory(inspect_pdf(form), exclusions=((2, "blank"),))
    with pytest.raises(CaptureError) as applied:
        apply_plan(plan, form, tmp_path / "result")
    assert str(applied.value) == str(created.value)
    assert not (tmp_path / "result").exists()


def test_plan_1_keeps_forms_untouched_by_the_gate(form):
    create_plan(form, ((1, 90),))


@pytest.mark.parametrize(
    ("pages", "message"),
    [
        ([["1:1", "1:2", "1:3", "1:1+copy"]], "more than once"),
        ([["1:1", "1:3"], ["1:2"]], "cannot be split"),
    ],
)
def test_plan_3_creation_and_apply(form, tmp_path, pages, message):
    wanted = layout(*pages)
    with pytest.raises(CaptureError, match=message) as created:
        create_batch_plan([form], wanted)
    plan = batch_plan_from_inventories([inspect_pdf(form)], wanted)
    with pytest.raises(CaptureError) as applied:
        apply_batch_plan(plan, [form], tmp_path / "result")
    assert str(applied.value) == str(created.value)
    assert not (tmp_path / "result").exists()


def test_plan_3_merging_the_same_form_twice(form, tmp_path):
    twin = tmp_path / "twin.pdf"
    shutil.copy(form, twin)
    wanted = layout(["1:1", "1:2", "1:3", "2:1", "2:2", "2:3"])
    with pytest.raises(CaptureError, match=r"Input 1 and input 2 .* same name") as created:
        create_batch_plan([form, twin], wanted)
    plan = batch_plan_from_inventories([inspect_pdf(form), inspect_pdf(twin)], wanted)
    with pytest.raises(CaptureError) as applied:
        apply_batch_plan(plan, [form, twin], tmp_path / "result")
    assert str(applied.value) == str(created.value)
    # Pages without widgets merge, and each input in its own output is no collision.
    create_batch_plan([form, twin], layout(["1:3", "2:3"], ["1:1", "1:2"], ["2:1", "2:2"]))


def test_plan_4_deskew_of_a_page_with_widgets(form, tmp_path):
    wanted = layout(["1:1~2.0", "1:2", "1:3"], version="layout/2")
    with pytest.raises(CaptureError, match="cannot be deskewed") as created:
        create_batch_plan([form], wanted)
    plan = _plan_from_inventories([inspect_pdf(form)], wanted)
    with pytest.raises(CaptureError) as applied:
        apply_batch_plan(plan, [form], tmp_path / "result")
    assert str(applied.value) == str(created.value)


@pytest.mark.parametrize("batch", [False, True])
def test_resume_gates_without_changing_existing_run(form, tmp_path, batch):
    inventory = inspect_pdf(form)
    plan = (
        batch_plan_from_inventories([inventory], layout(["1:1", "1:3"], ["1:2"]))
        if batch
        else plan_from_inventory(inventory, exclusions=((2, "blank"),))
    )
    output = tmp_path / "result"
    (output / ".spcap").mkdir(parents=True)
    (output / ".spcap" / "lock").touch()
    append_record(
        output,
        Started(
            plan_schema=plan.schema_version,
            plan_digest=plan.plan_digest,
            input_sha256=(inventory.source.sha256,),
            engine_versions={},
            isolation="limits-only",
            limits={},
            artifacts=("result.pdf",),
        ),
    )
    before = {p.relative_to(output): p.read_bytes() for p in output.rglob("*") if p.is_file()}
    with pytest.raises(CaptureError, match="cannot be split"):
        if batch:
            apply_batch_plan(plan, [form], output, resume=True)
        else:
            apply_plan(plan, form, output, resume=True)
    after = {p.relative_to(output): p.read_bytes() for p in output.rglob("*") if p.is_file()}
    assert before == after
