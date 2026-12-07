"""readiness/1: the model, its fixed vocabularies, and the consumer-contract tables (#25)."""

import io
import json
import re
from pathlib import Path
from typing import get_args

import pikepdf
import pypdfium2 as pdfium
import pytest
from pydantic import ValidationError

from iceshelf_capture import __version__, readiness
from iceshelf_capture.models_readiness import (
    READINESS_CHECKS,
    READINESS_REASONS,
    CheckName,
    Readiness,
    ReadinessCheck,
    ReadinessProbe,
    ReadinessReason,
)
from iceshelf_capture.worker_protocol import WorkerRequest

CONTRACT = Path(__file__).resolve().parents[1] / "docs" / "consumer-contract.md"

# Removing or renaming one of these needs readiness/2; adding a value is compatible.
PINNED_CHECKS = ("isolation", "pdfium", "qpdf", "zxing", "tesseract", "tessdata", "storage")
PINNED_REASONS = (
    "isolation_unavailable",
    "installation_mismatch",
    "isolation_not_enforced",
    "worker_timeout",
    "worker_crash",
    "worker_resource_limit",
    "worker_protocol",
    "worker_failed",
    "no_worker_result",
    "not_requested",
    "engine_unavailable",
    "engine_failed",
    "version_unsupported",
    "build_unsupported",
    "tessdata_missing",
    "directory_missing",
    "not_a_directory",
    "not_writable",
    "no_space",
    "below_threshold",
    "io_error",
    "storage_timeout",
    "probe_limit",
)


def entry(check, status="ok", reason=None, target=None) -> ReadinessCheck:
    return ReadinessCheck(check=check, target=target, status=status, reason=reason)


def fixed(**failed: str) -> list[ReadinessCheck]:
    """The five fixed checks, ok unless named; tesseract is skipped as not requested."""
    checks = []
    for name in ("isolation", "pdfium", "qpdf", "zxing"):
        checks.append(entry(name, "failed", failed[name]) if name in failed else entry(name))
    checks.append(entry("tesseract", "skipped", "not_requested"))
    return checks


def build(checks, status="ready") -> Readiness:
    return Readiness(status=status, package_version=__version__, checks=tuple(checks))


def section(heading: str) -> str:
    text = CONTRACT.read_text(encoding="utf-8")
    return text.split(f"\n{heading}\n", 1)[1].split("\n#", 1)[0]


def test_the_readiness_1_fields_are_pinned():
    assert list(Readiness.model_fields) == [
        "schema_version",
        "status",
        "package_version",
        "checks",
        "engines",
    ]
    assert list(ReadinessCheck.model_fields) == ["check", "target", "status", "reason"]
    assert Readiness.model_fields["schema_version"].default == "readiness/1"
    assert get_args(Readiness.model_fields["status"].annotation) == ("ready", "not_ready")
    assert get_args(ReadinessCheck.model_fields["status"].annotation) == ("ok", "failed", "skipped")


def test_the_vocabularies_keep_every_pinned_value_and_are_fixed_identifiers():
    assert set(PINNED_CHECKS) <= set(READINESS_CHECKS) == set(get_args(CheckName))
    assert set(PINNED_REASONS) <= set(READINESS_REASONS) == set(get_args(ReadinessReason))
    for name, meaning in READINESS_CHECKS.items():
        assert re.fullmatch(r"[a-z]+", name) and meaning.endswith(".")
    for reason, (status, checks, meaning) in READINESS_REASONS.items():
        assert re.fullmatch(r"[a-z]+(_[a-z]+)+", reason)
        assert status in ("failed", "skipped") and checks and set(checks) <= set(READINESS_CHECKS)
        assert meaning.endswith(".") and len(meaning) <= 200


def test_the_consumer_contract_documents_every_check_as_the_code_does():
    rows = re.findall(r"^\| `([a-z]+)` \| (.+) \|$", section("### Readiness checks"), re.M)
    assert len(rows) == len(dict(rows)), "a check is documented twice"
    assert dict(rows) == dict(READINESS_CHECKS)


def test_the_consumer_contract_documents_every_reason_as_the_code_does():
    pattern = r"^\| `([a-z_]+)` \| `(failed|skipped)` \| ((?:`[a-z]+`(?:, )?)+) \| (.+) \|$"
    rows = re.findall(pattern, section("### Readiness reasons"), re.M)
    documented = {
        reason: (status, tuple(re.findall(r"`([a-z]+)`", checks)), meaning)
        for reason, status, checks, meaning in rows
    }
    assert len(rows) == len(documented), "a reason is documented twice"
    assert documented == {reason: tuple(value) for reason, value in READINESS_REASONS.items()}


def test_the_documented_example_is_a_valid_readiness_1_document():
    example = re.search(r"```json\n(.+?)\n```", section("### readiness/1"), re.S).group(1)
    result = Readiness.model_validate_json(example)
    assert result.status == "not_ready"
    assert json.loads(result.model_dump_json()) == json.loads(example)


def test_status_follows_the_checks():
    assert build(fixed()).status == "ready"
    assert build(fixed(isolation="worker_crash"), "not_ready").status == "not_ready"
    with pytest.raises(ValidationError, match="ready"):
        build(fixed(isolation="worker_crash"), "ready")
    with pytest.raises(ValidationError, match="ready"):
        build(fixed(), "not_ready")


@pytest.mark.parametrize(
    "check",
    [
        dict(check="pdfium", status="ok", reason="engine_failed"),
        dict(check="pdfium", status="failed"),
        dict(check="tesseract", status="skipped"),
        dict(check="tesseract", status="failed", reason="not_requested"),
        dict(check="pdfium", status="failed", reason="below_threshold"),
        dict(check="storage", status="ok"),
        dict(check="storage", status="ok", target=0),
        dict(check="pdfium", status="ok", target=1),
        dict(check="pdfium", status="ok", reason="unknown_reason"),
        dict(check="network", status="ok"),
    ],
)
def test_a_check_entry_outside_the_vocabulary_or_its_rules_is_refused(check):
    with pytest.raises(ValidationError):
        ReadinessCheck(**check)


@pytest.mark.parametrize(
    "checks",
    [
        lambda: fixed()[1:],
        lambda: [*fixed(), entry("isolation")],
        lambda: [fixed()[1], fixed()[0], *fixed()[2:]],
        lambda: [*fixed(), entry("storage", target=2)],
        lambda: [*fixed(), entry("storage", target=1), entry("tessdata", target=1)],
        lambda: [*fixed(), entry("storage", target=1), entry("storage", target=1)],
    ],
)
def test_the_checks_have_a_fixed_order_and_consecutive_targets(checks):
    with pytest.raises(ValidationError, match="order"):
        build(checks())


def test_a_complete_document_round_trips_and_rejects_unknown_fields():
    result = build(
        [
            *fixed()[:4],
            entry("tesseract"),
            entry("tessdata", target=1),
            entry("tessdata", "failed", "tessdata_missing", target=2),
            entry("storage", target=1),
        ],
        "not_ready",
    )
    data = json.loads(result.model_dump_json())
    assert Readiness.model_validate_json(json.dumps(data)) == result
    for change in ({"schema_version": "readiness/2"}, {"extra": 1}):
        with pytest.raises(ValidationError):
            Readiness.model_validate_json(json.dumps({**data, **change}))


def test_the_worker_request_carries_ocr_languages_only_for_readiness():
    request = WorkerRequest(operation="readiness", input_path="x", ocr_languages=("deu", "osd"))
    assert request.ocr_languages == ("deu", "osd")
    for invalid in (("eng", "eng"), ("../eng",), ("Eng",), ("a" * 40,)):
        with pytest.raises(ValidationError):
            WorkerRequest(operation="readiness", input_path="x", ocr_languages=invalid)
    with pytest.raises(ValidationError):
        WorkerRequest(operation="inventory", input_path="x", ocr_languages=("eng",))


def test_the_worker_probe_names_the_engine_checks_in_order():
    facts = {
        "seccomp_filter": True,
        "no_new_privileges": True,
        "capabilities_dropped": True,
        "user_namespace": True,
        "network_isolated": True,
    }
    engines = [{"check": name, "reason": None} for name in ("pdfium", "qpdf", "zxing")]
    tesseract = {"check": "tesseract", "reason": "not_requested"}
    probe = {"isolation": facts, "engines": [*engines, tesseract], "tessdata": [], "identities": []}
    assert ReadinessProbe.model_validate_json(json.dumps(probe)).engines[3].reason == (
        "not_requested"
    )
    for broken in (
        {**probe, "engines": [*engines]},
        {**probe, "engines": [tesseract, *engines]},
        {**probe, "engines": [*engines, {"check": "tesseract", "reason": "below_threshold"}]},
        {**probe, "isolation": {**facts, "extra": True}},
    ):
        with pytest.raises(ValidationError):
            ReadinessProbe.model_validate_json(json.dumps(broken))


def test_the_bundled_job_input_is_a_clean_one_page_pdf_with_a_dark_square():
    """The parent ships bytes only; this test process may read them with both engines."""
    data = readiness.PROBE_PDF
    assert data.startswith(b"%PDF-") and data.rstrip().endswith(b"%%EOF")
    with pikepdf.open(io.BytesIO(data)) as pdf:
        assert len(pdf.pages) == 1 and pdf.check_pdf_syntax() == []
    document = pdfium.PdfDocument(data)
    try:
        image = document[0].render(scale=1).to_pil().convert("L")
    finally:
        document.close()
    assert image.size == (72, 72)
    assert image.getpixel((36, 36)) < 64 and image.getpixel((4, 4)) > 192
