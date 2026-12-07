"""The error/1 catalogue and the report built from any exception (#187)."""

import pickle
import re
from pathlib import Path
from typing import get_args

import pytest
from pydantic import ValidationError

from iceshelf_capture.diagnostics import MAX_MESSAGE, ErrorReport, error_report
from iceshelf_capture.errors import (
    CATALOGUE,
    MESSAGES,
    OUTPUT_CHECKS,
    Action,
    CaptureError,
    DeskewRejectedError,
    ErrorCode,
    IsolationCode,
    IsolationError,
    OutputCheck,
    RejectedDeskew,
    output_invalid,
)
from iceshelf_capture.models_batch import Layout

CONTRACT = Path(__file__).resolve().parents[1] / "docs" / "consumer-contract.md"
SECRET = "SYNTHETIC-PRIVATE-MARKER"
REJECTED = RejectedDeskew(reference="1:2~0.41", output_index=1, page_index=2, reason="truncation")


def test_the_catalogue_describes_exactly_the_declared_codes():
    assert set(CATALOGUE) == set(get_args(ErrorCode))
    assert set(get_args(IsolationCode)) < set(CATALOGUE)
    for code, entry in CATALOGUE.items():
        assert re.fullmatch(r"[A-Z][A-Z_]+", code)
        assert entry.action in get_args(Action)
        assert entry.meaning.endswith(".")


def documented_codes() -> dict[str, str]:
    """Code and action of every row of the catalogue table in the consumer contract."""
    section = (
        CONTRACT.read_text(encoding="utf-8").split("## Error codes", 1)[1].split("\n## ", 1)[0]
    )
    rows = re.findall(r"^\| `([A-Z_]+)` \| `([a-z]+)` \| .+ \|$", section, flags=re.MULTILINE)
    assert len(rows) == len(dict(rows)), "a code is documented twice"
    return dict(rows)


def test_the_consumer_contract_documents_every_code_with_its_action():
    assert documented_codes() == {code: entry.action for code, entry in CATALOGUE.items()}


def test_no_action_promises_that_a_repeat_is_safe():
    """Retry is never an action: after a failed Apply the run status decides (#187)."""
    assert set(get_args(Action)) == {"correct", "recover", "operator"}
    for entry in CATALOGUE.values():
        assert "safe to repeat" not in entry.meaning and "retry" not in entry.meaning.lower()


def test_a_plain_capture_error_is_a_coded_value_error_with_its_old_text():
    error = CaptureError("Rotation must be 90, 180 or 270 degrees clockwise.")
    assert isinstance(error, ValueError)
    assert (error.code, dict(error.context)) == ("REJECTED", {})
    assert error.args == ("Rotation must be 90, 180 or 270 degrees clockwise.",)
    assert str(error) == "Rotation must be 90, 180 or 270 degrees clockwise."


def test_existing_catches_still_see_coded_errors():
    for error in (
        CaptureError("stale", code="PLAN_STALE", context={"input": 2}),
        IsolationError("WORKER_TIMEOUT"),
        DeskewRejectedError("rejected", (REJECTED,)),
    ):
        with pytest.raises(ValueError):
            raise error
        with pytest.raises(CaptureError):
            raise error
    assert str(IsolationError("WORKER_TIMEOUT")) == (
        "WORKER_TIMEOUT: PDF processing exceeded its time limit."
    )


@pytest.mark.parametrize(
    "error",
    [
        CaptureError("plain"),
        CaptureError("stale", code="PLAN_STALE", context={"input": 2}),
        IsolationError("INPUT_REJECTED", "Encrypted PDFs are not supported in this slice."),
        IsolationError("WORKER_CRASH", context={"worker": "internal_error"}),
        IsolationError("WORKER_TIMEOUT"),
        output_invalid("deskew_foreground"),
        DeskewRejectedError("rejected", (REJECTED,)),
    ],
    ids=lambda error: f"{type(error).__name__}-{error.code}",
)
def test_errors_keep_code_context_and_text_across_processes(error):
    """A host's task pool pickles the exception; IsolationError could not be restored."""
    # Trusted data: the bytes come from the object built two lines above, in this process.
    copy = pickle.loads(pickle.dumps(error))
    assert type(copy) is type(error)
    assert (copy.code, dict(copy.context), str(copy)) == (
        error.code,
        dict(error.context),
        str(error),
    )
    assert error_report(copy) == error_report(error)


def validation_error() -> ValidationError:
    with pytest.raises(ValidationError) as caught:
        Layout.model_validate_json(f'{{"schema_version": "layout/1", "{SECRET}": "{SECRET}"}}')
    return caught.value


@pytest.mark.parametrize(
    "error,code,action,context",
    [
        (CaptureError("plain"), "REJECTED", "correct", {}),
        (
            CaptureError("stale", code="PLAN_STALE", context={"input": 2}),
            "PLAN_STALE",
            "correct",
            {"input": 2},
        ),
        (IsolationError("ISOLATION_UNAVAILABLE"), "ISOLATION_UNAVAILABLE", "operator", {}),
        (
            IsolationError("WORKER_CRASH", context={"worker": "os_error"}),
            "WORKER_CRASH",
            "operator",
            {"worker": "os_error"},
        ),
        (
            output_invalid("page_links"),
            "OUTPUT_INVALID",
            "operator",
            {"check": "page_links"},
        ),
        (
            DeskewRejectedError("rejected", (REJECTED,)),
            "DESKEW_REJECTED",
            "correct",
            {
                "rejected": [
                    {
                        "reference": "1:2~0.41",
                        "output_index": 1,
                        "page_index": 2,
                        "reason": "truncation",
                    }
                ]
            },
        ),
        (
            FileExistsError(17, SECRET, f"/{SECRET}/run"),
            "OUTPUT_EXISTS",
            "recover",
            {"errno": "EEXIST"},
        ),
        (
            PermissionError(13, SECRET, f"/{SECRET}/run"),
            "IO_ERROR",
            "operator",
            {"errno": "EACCES"},
        ),
        (OSError(SECRET), "IO_ERROR", "operator", {"errno": "OSError"}),
        (KeyError(SECRET), "INTERNAL", "operator", {"type": "KeyError"}),
    ],
    ids=lambda value: value if isinstance(value, str) and value.isupper() else None,
)
def test_every_exception_maps_to_one_code_without_foreign_text(error, code, action, context):
    report = error_report(error)
    assert (report.code, report.action, report.context) == (code, action, context)
    assert SECRET not in report.model_dump_json()
    assert ErrorReport.model_validate_json(report.model_dump_json()) == report


def test_a_validation_error_reports_locations_and_types_only():
    report = error_report(validation_error())
    assert (report.code, report.action) == ("SCHEMA_INVALID", "correct")
    assert report.context["total"] == len(report.context["issues"]) >= 1
    assert all(re.fullmatch(r"[^:]+: [a-z_]+", issue) for issue in report.context["issues"])
    assert SECRET not in report.model_dump_json()


def test_a_code_outside_the_catalogue_falls_back_to_rejected():
    class HostError(CaptureError):
        code = "HOST_SPECIFIC"

    assert error_report(HostError("host")).code == "REJECTED"


def test_a_context_that_is_not_json_is_dropped_instead_of_failing_the_report():
    error = CaptureError("host", code="PLAN_STALE", context={"input": {1, 2}})
    report = error_report(error)
    assert (report.code, report.context) == ("PLAN_STALE", {})


def test_the_message_is_bounded_and_the_report_is_strict():
    report = error_report(CaptureError("x" * 5000))
    assert 0 < len(report.message) <= MAX_MESSAGE
    with pytest.raises(ValidationError):
        ErrorReport(code="NOT_A_CODE", action="correct", message="m", context={})
    with pytest.raises(ValidationError):
        ErrorReport(code="REJECTED", action="retry", message="m", context={})


def documented_checks() -> dict[str, str]:
    """Value and meaning of every row of the output-check table in the consumer contract."""
    section = (
        CONTRACT.read_text(encoding="utf-8").split("### Output checks", 1)[1].split("\n#", 1)[0]
    )
    rows = re.findall(r"^\| `([a-z_]+)` \| (.+) \|$", section, flags=re.MULTILINE)
    assert len(rows) == len(dict(rows)), "a check is documented twice"
    return dict(rows)


def test_output_checks_are_fixed_vocabulary_without_content():
    """#207: an identifier, never a path, document text, structure, or caller text."""
    assert set(OUTPUT_CHECKS) == set(get_args(OutputCheck))
    for check, meaning in OUTPUT_CHECKS.items():
        assert re.fullmatch(r"[a-z]+(_[a-z]+)+", check)
        assert meaning.endswith(".") and len(meaning) <= 100


def test_the_consumer_contract_documents_every_output_check_as_the_code_does():
    assert documented_checks() == dict(OUTPUT_CHECKS)


@pytest.mark.parametrize("check", sorted(OUTPUT_CHECKS))
def test_an_output_failure_reports_its_check_and_nothing_else(check):
    error = output_invalid(check)
    report = error_report(error)
    assert (report.code, report.action, report.context) == (
        "OUTPUT_INVALID",
        "operator",
        {"check": check},
    )
    assert error.detail is None and str(error) == f"OUTPUT_INVALID: {MESSAGES['OUTPUT_INVALID']}"


@pytest.mark.parametrize(
    "code,check",
    [
        ("OUTPUT_INVALID", SECRET),
        ("OUTPUT_INVALID", f"/{SECRET}/result-1.pdf"),
        ("OUTPUT_INVALID", "Output Size"),
        ("WORKER_CRASH", "output_size"),
        ("INPUT_REJECTED", "output_size"),
    ],
)
def test_a_check_outside_the_vocabulary_or_for_another_code_is_refused(code, check):
    with pytest.raises(TypeError) as caught:
        IsolationError(code, context={"check": check})
    assert SECRET not in str(caught.value)
