"""Policy preflight runs on the exact inputs, before result publication or journals."""

import pytest
from typer.testing import CliRunner

from iceshelf_capture.batch_compose import (
    batch_plan_from_inventories,
    create_batch_plan,
    parse_layout,
)
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.cli import app
from iceshelf_capture.core import inspect_features
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.execution import apply_plan
from iceshelf_capture.feature_policy import check_features
from iceshelf_capture.models_batch import LayoutOutputV2, LayoutV2
from iceshelf_capture.pdf_io import inspect_pdf
from iceshelf_capture.planning import create_plan, plan_from_inventory
from iceshelf_capture.worker_runner import inventory_snapshot_result
from tests.feature_helpers import make_feature_pdf

LAYOUT = parse_layout(b'{"schema_version":"layout/1","outputs":[{"pages":["1:1"]}]}')


@pytest.mark.parametrize("version", [1, 2, 3, 4])
@pytest.mark.parametrize(
    ("variant", "label"),
    [
        ("signatures", "digital signature"),
        ("portfolio", "portfolio"),
        ("acroform", "form fields"),
        ("widget", "form fields"),
        ("xfa", "XFA"),
        ("optional_content", "optional content"),
        ("link_dest_name", "named-destination links"),
    ],
)
def test_policy_preflight(tmp_path, version, variant, label):
    path = make_feature_pdf(tmp_path / "source.pdf", variant)
    original = path.read_bytes()
    inventory = inspect_pdf(path)
    # PDF-free builders intentionally cannot gate; Apply must catch even these plans.
    if version <= 2:
        plan = plan_from_inventory(inventory, ((1, 90),), order=(1,) if version == 2 else None)

        def apply():
            return apply_plan(plan, path, tmp_path / "result")

        def create():
            return create_plan(path, ((1, 90),), order=(1,) if version == 2 else None)
    else:
        plan = batch_plan_from_inventories([inventory], LAYOUT)
        layout = LAYOUT
        if version == 4:
            layout = LayoutV2(schema_version="layout/2", outputs=(LayoutOutputV2(pages=("1:1",)),))
            # Build the PDF-free plan/4 so the forbidden bytes do reach Apply's gate.
            from iceshelf_capture.batch_compose import _plan_from_inventories

            plan = _plan_from_inventories([inventory], layout)

        def apply():
            return apply_batch_plan(plan, [path], tmp_path / "result")

        def create():
            return create_batch_plan([path], layout)

    # A readable form passes the policy; the plan-aware form gate decides on the mapping.
    rejected = variant in ("signatures", "portfolio") or (
        version != 1 and variant not in ("link_dest_name", "acroform")
    )
    if rejected:
        with pytest.raises(CaptureError, match=label) as applied:
            apply()
        assert not (tmp_path / "result").exists()
        with pytest.raises(CaptureError) as planned:
            create()
        assert str(applied.value) == str(planned.value)
    else:
        create()
        apply()
        assert (tmp_path / "result" / "COMPLETE").exists()
    assert path.read_bytes() == original


@pytest.mark.parametrize("version", [1, 2, 3, 4])
def test_non_rejected_features_still_pass(tmp_path, version):
    path = make_feature_pdf(
        tmp_path / "source.pdf", "outlines", "pdfa_attribute", "embedded_files", "open_js"
    )
    if version <= 2:
        plan = create_plan(path, ((1, 90),), order=(1,) if version == 2 else None)
        apply_plan(plan, path, tmp_path / "result")
    else:
        layout = (
            LAYOUT
            if version == 3
            else LayoutV2(schema_version="layout/2", outputs=(LayoutOutputV2(pages=("1:1",)),))
        )
        plan = create_batch_plan([path], layout)
        apply_batch_plan(plan, [path], tmp_path / "result")
    assert (tmp_path / "result" / "COMPLETE").exists()


def test_public_features_distinguish_a_malformed_form_and_its_rewrite_policy(tmp_path):
    path = make_feature_pdf(tmp_path / "form.pdf", "widget")
    features = inspect_features(path)
    assert features.form_problem == "invalid_or_unbounded"
    check_features(features, rewrite_only=True)
    with pytest.raises(CaptureError) as rejected:
        check_features(features, rewrite_only=False)
    assert rejected.value.code == "UNSUPPORTED_FEATURE"


def test_message_names_every_offending_feature(tmp_path):
    path = make_feature_pdf(
        tmp_path / "source.pdf",
        "signatures",
        "xfa",
        "optional_content",
        "portfolio",
        "link_dest_name",
    )
    features = inventory_snapshot_result(path.read_bytes(), mode="limits-only").features
    with pytest.raises(CaptureError) as exc:
        check_features(features, rewrite_only=False)
    assert str(exc.value) == (
        "The PDF uses features this processing cannot keep: digital signature, portfolio, "
        "form fields (malformed, ambiguous, or beyond supported bounds), XFA, "
        "optional content (malformed, ambiguous, or beyond supported bounds). "
        "See the PDF support matrix (#19)."
    )


def test_cli_plan_creation_same_message_and_no_file(tmp_path):
    path = make_feature_pdf(tmp_path / "source.pdf", "signatures")
    runner = CliRunner()
    result = runner.invoke(
        app, ["plan", "create", str(path), "--rotate", "1:90", "--output", str(tmp_path / "p.json")]
    )
    assert result.exit_code == 1
    assert "digital signature, form fields" not in result.output  # plan/1 preserves forms
    assert "digital signature. See the PDF support matrix (#19)." in result.output
    assert not (tmp_path / "p.json").exists()


@pytest.mark.parametrize("variant", ["signatures", "widget", "optional_content"])
def test_second_batch_input_is_gated(tmp_path, variant):
    plain = make_feature_pdf(tmp_path / "plain.pdf")
    signed = make_feature_pdf(tmp_path / "signed.pdf", variant)
    layout = parse_layout(b'{"schema_version":"layout/1","outputs":[{"pages":["1:1","2:1"]}]}')
    plan = batch_plan_from_inventories([inspect_pdf(plain), inspect_pdf(signed)], layout)
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    with pytest.raises(CaptureError, match="PDF support matrix"):
        apply_batch_plan(plan, [plain, signed], tmp_path / "result")
    with pytest.raises(CaptureError, match="PDF support matrix"):
        create_batch_plan([plain, signed], layout)
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before
    assert not (tmp_path / "result").exists()


@pytest.mark.parametrize("batch", [False, True])
def test_resume_gates_without_changing_existing_run(tmp_path, batch):
    from iceshelf_capture.journal import Started, append_record

    path = make_feature_pdf(tmp_path / "signed.pdf", "signatures")
    inventory = inspect_pdf(path)
    plan = (
        batch_plan_from_inventories([inventory], LAYOUT)
        if batch
        else plan_from_inventory(inventory, ((1, 90),))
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
    with pytest.raises(CaptureError, match="digital signature"):
        if batch:
            apply_batch_plan(plan, [path], output, resume=True)
        else:
            apply_plan(plan, path, output, resume=True)
    after = {p.relative_to(output): p.read_bytes() for p in output.rglob("*") if p.is_file()}
    assert before == after


def test_cli_compose_rejects_before_plan_publication(tmp_path):
    path = make_feature_pdf(tmp_path / "form.pdf", "widget")
    layout = tmp_path / "layout.json"
    layout.write_text(LAYOUT.model_dump_json())
    result = CliRunner().invoke(
        app,
        [
            "plan",
            "compose",
            "--input",
            str(path),
            "--layout",
            str(layout),
            "--output",
            str(tmp_path / "p.json"),
        ],
    )
    assert result.exit_code == 1
    assert "form fields (malformed" in result.output
    assert not (tmp_path / "p.json").exists()
