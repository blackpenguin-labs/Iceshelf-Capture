"""Inputs the support matrix rejects, for every operation and at every gate (#19)."""

import pikepdf
import pytest
from typer.testing import CliRunner

from iceshelf_capture.cli import app
from iceshelf_capture.diagnostics import ErrorReport, error_report
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.journal import Started, append_record
from iceshelf_capture.publication import sha256
from tests.feature_helpers import add_feature
from tests.support_matrix_helpers import (
    OPERATIONS,
    assert_outputs,
    assert_rejected,
    identity_pdf,
    originals,
    prepare,
    removed,
    scan_pdf,
)

# Fixture variant and the feature name the rejection message has to contain.
LABELS = {
    "signatures": "digital signature",
    "sigwidget": "digital signature",
    "sigflags": "digital signature",
    "perms": "digital signature",
    "portfolio": "portfolio",
    "xfa": "XFA",
    "hybrid": "XFA",
}
UNREADABLE = ("encrypted", "damaged")
# One variant per row of the matrix runs through every operation.
EVERY_OPERATION = ("signatures", "portfolio", "xfa", "encrypted", "damaged")
# The other forms of the same evidence reach the same rule; one operation each shows that
# the rule sees them (tests/test_features.py covers their detection).
ONE_OPERATION = (
    ("sigwidget", "reorder"),
    ("sigflags", "rotate"),
    ("perms", "rotate"),
    ("hybrid", "rotate"),
    ("hybrid", "reorder"),
)
CASES = [
    (variant, operation, position)
    for variant in EVERY_OPERATION
    for operation in OPERATIONS
    for position in ((0, 1) if operation == "merge" else (0,))
] + [(variant, operation, 0) for variant, operation in ONE_OPERATION]


def _spoil(path, variant):
    if variant == "encrypted":
        with pikepdf.open(path, allow_overwriting_input=True) as pdf:
            pdf.save(path, encryption=pikepdf.Encryption(owner="owner", user="synthetic"))
    else:
        data = path.read_bytes()
        path.write_bytes(data[: len(data) // 2])
    return path


def make_sources(tmp_path, variant, operation, position):
    """The inputs of ``operation``; input ``position`` carries the feature or is unreadable."""

    def change(pdf):
        for name in ("acroform", "xfa") if variant == "hybrid" else (variant,):
            add_feature(pdf, name)

    tmp_path.mkdir(exist_ok=True)

    def build(path, carries, **options):
        factory = scan_pdf if operation == "deskew" else identity_pdf
        if variant in UNREADABLE:
            made = factory(path, **options)
            return _spoil(made, variant) if carries else made
        return factory(path, change=change if carries else None, **options)

    first = build(tmp_path / "first.pdf", position == 0)
    if operation != "merge":
        return [first]
    return [first, build(tmp_path / "second.pdf", position == 1, label="OTHER")]


@pytest.mark.parametrize(("variant", "operation", "position"), CASES)
def test_the_input_is_rejected_by_the_planner_and_by_apply(tmp_path, variant, operation, position):
    sources = make_sources(tmp_path, variant, operation, position)
    output = tmp_path / "run"
    if variant in ("xfa", "hybrid") and operation == "rotate":
        before = originals(sources)
        prepared = prepare(operation, sources)
        prepared.apply(output)
        assert_outputs(prepared, sources, output)
        with pikepdf.open(output / "result.pdf") as pdf:
            assert str(pdf.Root.AcroForm.XFA) == "synthetic"
        assert removed(output) == set()
        assert originals(sources) == before
        return
    unreadable = variant in UNREADABLE
    code = "INPUT_REJECTED" if unreadable else "UNSUPPORTED_FEATURE"
    calls = [lambda: prepare(operation, sources)]
    # Apply has its own gate. A plan made for clean twins of the files reaches it for every
    # operation, deskew included; where a plan can be built from the inventory of the files
    # themselves, that plan has to be refused as well.
    twins = prepare(operation, make_sources(tmp_path / "twin", "signatures", operation, -1))
    calls.append(lambda: twins.apply(output, sources=sources))
    if operation != "deskew":
        if unreadable:
            calls.append(lambda: prepare(operation, sources, checked=False))
        else:
            unchecked = prepare(operation, sources, checked=False)
            calls.append(lambda: unchecked.apply(output))
    for call in calls:
        error = assert_rejected(
            call, sources=sources, output=output, code=code, mentions=LABELS.get(variant)
        )
        assert error_report(error).action == "correct"


@pytest.mark.parametrize("variant", ["portfolio", "xfa", *UNREADABLE])
@pytest.mark.parametrize("operation", ["reorder", "split"])
def test_resume_is_rejected_without_changing_the_existing_run(tmp_path, variant, operation):
    """Like the signature case in test_feature_policy: the gate precedes any use of the run."""
    spoiled = variant in UNREADABLE
    # An unreadable source has no plan of its own: plan for the readable file, then spoil it.
    sources = make_sources(
        tmp_path, "signatures" if spoiled else variant, operation, 1 if spoiled else 0
    )
    prepared = prepare(operation, sources, checked=False)
    digest = sha256(sources[0].read_bytes())
    if spoiled:
        _spoil(sources[0], variant)
    output = tmp_path / "run"
    (output / ".spcap").mkdir(parents=True)
    (output / ".spcap" / "lock").touch()
    append_record(
        output,
        Started(
            plan_schema=prepared.plan.schema_version,
            plan_digest=prepared.plan.plan_digest,
            input_sha256=(digest,),
            engine_versions={},
            isolation="limits-only",
            limits={},
            artifacts=("result.pdf",),
        ),
    )

    def snapshot():
        return {p.relative_to(output): p.read_bytes() for p in output.rglob("*") if p.is_file()}

    run, files = snapshot(), originals(sources)
    with pytest.raises(CaptureError) as caught:
        prepared.apply(output, resume=True)
    report = error_report(caught.value)
    expected = "INPUT_REJECTED" if spoiled else "UNSUPPORTED_FEATURE"
    assert (report.code, report.action) == (expected, "correct")
    assert spoiled or LABELS[variant] in report.message
    assert snapshot() == run
    assert originals(sources) == files


@pytest.mark.parametrize("variant", ["signatures", "portfolio", "xfa"])
def test_the_cli_reports_the_rejection_as_one_json_line(tmp_path, variant):
    source = make_sources(tmp_path, variant, "reorder", 0)[0]
    plan = tmp_path / "plan.json"
    arguments = ["plan", "create", str(source), "--order", "3,2,1", "--output", str(plan)]
    result = CliRunner().invoke(app, ["--error-format", "json", *arguments])
    assert result.exit_code == 1
    assert result.stdout == ""
    lines = [line for line in result.stderr.splitlines() if not line.startswith("Warning:")]
    assert len(lines) == 1 and str(tmp_path) not in result.stderr
    report = ErrorReport.model_validate_json(lines[0])
    assert (report.code, report.action) == ("UNSUPPORTED_FEATURE", "correct")
    assert LABELS[variant] in report.message
    assert not plan.exists()
