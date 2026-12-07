"""Synthetic device replay and fail-closed producer integration."""

import ast
import json
import signal
from pathlib import Path

import pytest
from typer.testing import CliRunner

from iceshelf_capture import escl_pull as pull_module
from iceshelf_capture import pdf_io
from iceshelf_capture.cli import app
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.escl_pull import escl_pull, layout
from iceshelf_capture.intake_store import exclusive_lock, list_intakes
from iceshelf_capture.publication import sha256
from tests.escl_sim import (
    DocumentResponse,
    EsclSimulator,
    TimelineStep,
    blocking_next_document,
    e1_one_sheet,
    e2_duplex_stack,
    e3_panel_cancel,
    e6_empty_adf,
    images_completed_mismatch,
    malformed_scanner_status,
    oversized_document,
    retries_503_then_success,
    synthetic_pdf,
    two_documents_in_job,
)


@pytest.fixture
def roots(tmp_path):
    spool, state = tmp_path / "spool", tmp_path / "state"
    spool.mkdir()
    state.mkdir(mode=0o700)
    return spool, state


def run(sim, roots, **kwargs):
    return escl_pull(
        sim.url,
        *roots,
        pin=sim.tls.fingerprint_sha256,
        mode="limits-only",
        poll_interval=0.005,
        **kwargs,
    )


@pytest.mark.parametrize(
    "scenario,pages,duplex", [(e1_one_sheet(), 1, False), (e2_duplex_stack(), 26, True)]
)
def test_recorded_completed_jobs_and_ingest(roots, tls_material, scenario, pages, duplex, tmp_path):
    with EsclSimulator(scenario, tls_material) as sim:
        report = run(sim, roots, duplex=duplex)
        assert report.outcome == "promoted", report
        assert report.job_state == "Completed"
        assert report.receipt.page_count == pages
        assert report.receipt.sha256 == sha256(scenario.next_documents[0].data)
        batch = roots[0] / report.receipt.location
        assert (batch / report.receipt.staging_name).read_bytes() == scenario.next_documents[0].data
        assert sim.scan_settings.duplex == duplex
        assert sim.scan_settings.input_source == "Feeder"
        assert sim.scan_settings.document_format_ext == "application/pdf"
        assert all(r.headers["Host"] == sim.url.removeprefix("https://") for r in sim.requests)
        assert sim.requests[-1].method == "DELETE"
    result = CliRunner().invoke(
        app,
        ["ingest", str(roots[0]), "--store", str(tmp_path / "store"), "--min-age", "0"],
    )
    assert result.exit_code == 0, result.output
    records = list_intakes(tmp_path / "store")
    assert len(records) == 1
    assert records[0].files[0].sha256 == report.receipt.sha256


@pytest.mark.parametrize(
    "scenario,state", [(e3_panel_cancel(), "Canceled"), (e6_empty_adf(), "Aborted")]
)
def test_no_document(roots, tls_material, scenario, state):
    # E6's initial empty precheck is tested separately. Replay the post-precheck empty race.
    scenario.initial_adf_state = "ScannerAdfLoaded"
    with EsclSimulator(scenario, tls_material) as sim:
        report = run(sim, roots)
        assert report.outcome == "no_document"
        assert report.job_state == state
        assert sim.requests[-1].method == "DELETE"
    assert not list(roots[0].iterdir())
    assert not list((roots[1] / "quarantine").iterdir())


@pytest.mark.parametrize("busy", [False, True])
def test_precheck_refuses_without_job(roots, tls_material, busy):
    scenario = e6_empty_adf()
    if busy:
        scenario.initial_adf_state = "ScannerAdfLoaded"
        scenario.initial_pwg_state = "Processing"
    with EsclSimulator(scenario, tls_material) as sim:
        assert run(sim, roots).outcome == "refused"
        assert [r.method for r in sim.requests] == ["GET"]


def test_separate_document_timeout(roots, tls_material):
    with EsclSimulator(blocking_next_document(delay=2), tls_material) as sim:
        assert run(sim, roots, timeout=1, document_timeout=10).outcome == "promoted"


@pytest.mark.parametrize("exhaust", [False, True])
def test_503_retries_bounded(roots, tls_material, exhaust):
    scenario = retries_503_then_success(retries=2, retry_after=0)
    with EsclSimulator(scenario, tls_material) as sim:
        report = run(sim, roots, max_attempts=2 if exhaust else 3)
        assert report.outcome == ("failed" if exhaust else "promoted")
        gets = [r for r in sim.requests if r.path.endswith("/NextDocument")]
        assert len(gets) == (2 if exhaust else 4)
        assert sim.requests[-1].method == "DELETE"


def test_request_timeout_deletes_job(roots, tls_material):
    with EsclSimulator(blocking_next_document(delay=0.2), tls_material) as sim:
        report = run(sim, roots, document_timeout=0.03)
        assert report.outcome == "failed"
        assert sim.requests[-1].method == "DELETE"
    assert not list(roots[0].iterdir())
    assert not list((roots[1] / "downloads").iterdir())


def test_oversized_discarded(roots, tls_material, monkeypatch):
    monkeypatch.setattr(pdf_io, "MAX_INPUT_BYTES", 1024)
    with EsclSimulator(oversized_document(total_bytes=65536), tls_material) as sim:
        report = run(sim, roots)
        assert report.outcome == "quarantined"
        assert report.reason == "too_large"
        assert sim.requests[-1].method == "DELETE"
    assert not list(roots[0].iterdir())
    assert not list((roots[1] / "downloads").iterdir())


def test_malformed_xml_and_wrong_pin(roots, tls_material, other_tls_material):
    with EsclSimulator(malformed_scanner_status(), tls_material) as sim:
        assert run(sim, roots).outcome == "failed"
        assert not any(r.method == "POST" for r in sim.requests)
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        report = escl_pull(sim.url, *roots, pin=other_tls_material.fingerprint_sha256)
        assert report.outcome == "failed"
        assert not sim.requests  # TLS handshake is not an HTTP request.


@pytest.mark.parametrize(
    "scenario,reason",
    [
        (images_completed_mismatch(), "image_count_mismatch"),
        (two_documents_in_job(), "document_count"),
    ],
)
def test_machine_readable_quarantine(roots, tls_material, scenario, reason):
    with EsclSimulator(scenario, tls_material) as sim:
        report = run(sim, roots)
        assert report.outcome == "quarantined"
        assert report.reason == reason
        assert all(r.reason == reason for r in report.quarantine_receipts)
        assert len(report.quarantine_receipts) == report.document_count
        assert sim.requests[-1].method == "DELETE"
    assert not list(roots[0].iterdir())


@pytest.mark.parametrize(
    "adf",
    [
        "ScannerAdfJam",
        "ScannerAdfMispick",
        "ScannerAdfMultipickDetected",
        "ScannerAdfCoverOpen",
        "UnknownFault",
    ],
)
def test_adf_fault_even_when_job_completes(roots, tls_material, adf):
    scenario = e1_one_sheet(delay=1)
    scenario.timeline[0] = TimelineStep("Processing", 1, adf)
    with EsclSimulator(scenario, tls_material) as sim:
        report = run(sim, roots)
        assert report.job_state == "Completed"
        assert adf in report.adf_states
        assert report.reason == "adf_fault"
        assert report.quarantine_receipts[0].reason == "adf_fault"
    assert not list(roots[0].iterdir())


@pytest.mark.parametrize(
    "case,reason", [("aborted", "job_not_completed"), ("invalid", "inspect_failed")]
)
def test_rejected_document(roots, tls_material, case, reason):
    scenario = e1_one_sheet()
    if case == "aborted":
        scenario.timeline[-1] = TimelineStep("Aborted", 1, "ScannerAdfEmpty", after_documents=1)
    else:
        scenario.next_documents = [DocumentResponse(b"not a PDF")]
    with EsclSimulator(scenario, tls_material) as sim:
        report = run(sim, roots)
        assert report.reason == reason
        assert sim.requests[-1].method == "DELETE"


def test_concurrent_lock_and_cli_report(roots, tls_material):
    handlers = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)}
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        args = [
            "escl-pull",
            sim.url,
            str(roots[0]),
            "--state",
            str(roots[1]),
            "--pin",
            sim.tls.fingerprint_sha256,
            "--isolation",
            "limits-only",
        ]
        with exclusive_lock(roots[1] / "lock", "busy"):
            result = CliRunner().invoke(app, args)
        assert result.exit_code == 5, result.output
        assert json.loads(result.stdout)["reason"] == "lock_held"
        assert not sim.requests
        result = CliRunner().invoke(app, args)
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["schema_version"] == "escl-pull/1"
    assert {s: signal.getsignal(s) for s in handlers} == handlers


@pytest.mark.parametrize(
    "scenario,exit_code",
    [
        (e3_panel_cancel(), 3),
        (e6_empty_adf(), 3),
        (images_completed_mismatch(), 2),
        (malformed_scanner_status(), 4),
    ],
)
def test_cli_exit_codes(roots, tls_material, scenario, exit_code):
    with EsclSimulator(scenario, tls_material) as sim:
        result = CliRunner().invoke(
            app,
            [
                "escl-pull",
                sim.url,
                str(roots[0]),
                "--state",
                str(roots[1]),
                "--pin",
                sim.tls.fingerprint_sha256,
                "--isolation",
                "limits-only",
            ],
        )
        assert result.exit_code == exit_code, result.output
        assert json.loads(result.stdout)["schema_version"] == "escl-pull/1"


def test_recovery_quarantines_unreceipted_and_removes_partial(roots):
    spool, state = roots
    with layout(spool, state):
        pass
    (state / "downloads" / "scan.pdf").write_bytes(synthetic_pdf())
    (state / "downloads" / ".download-partial").write_bytes(b"partial")
    with layout(spool, state) as (_, _, recovered):
        assert [r.reason for r in recovered] == ["interrupted"]
    assert not list((state / "downloads").iterdir())
    assert len(list((state / "quarantine").iterdir())) == 1
    assert not list(spool.iterdir())


def test_job_byte_budget_discards_the_excess(roots, tls_material, monkeypatch):
    monkeypatch.setattr(pull_module, "MAX_JOB_BYTES", 2048)
    scenario = e1_one_sheet()
    scenario.next_documents = [
        DocumentResponse(b"a" * 1500),
        DocumentResponse(b"b" * 1500),
    ]
    with EsclSimulator(scenario, tls_material) as sim:
        report = run(sim, roots)
        assert report.outcome == "quarantined"
        assert report.reason == "too_large"
        assert report.document_count == 1
        assert [r.reason for r in report.quarantine_receipts] == ["too_large"]
        assert sim.requests[-1].method == "DELETE"
    assert not list(roots[0].iterdir())
    assert list((roots[1] / "downloads").iterdir()) == []
    retained = [p for p in (roots[1] / "quarantine").rglob("*") if p.is_file()]
    assert sum(p.stat().st_size for p in retained) <= 2048


def test_third_document_is_not_stored(roots, tls_material):
    documents = [b"first", b"second", b"third"]
    scenario = e1_one_sheet()
    scenario.next_documents = [DocumentResponse(data) for data in documents]
    with EsclSimulator(scenario, tls_material) as sim:
        report = run(sim, roots)
        assert report.outcome == "quarantined"
        assert report.reason == "document_count"
        assert report.document_count == 2
        assert len(report.quarantine_receipts) == 2
        assert all(r.reason == "document_count" for r in report.quarantine_receipts)
        assert sim.requests[-1].method == "DELETE"
    assert not list(roots[0].iterdir())
    assert list((roots[1] / "downloads").iterdir()) == []
    stored = sorted(p.read_bytes() for p in (roots[1] / "quarantine").rglob("*") if p.is_file())
    assert stored == sorted(documents[:2])


def test_breached_budget_stays_bounded_after_reopen(roots, tls_material, monkeypatch):
    monkeypatch.setattr(pull_module, "MAX_JOB_BYTES", 2048)
    breached = e1_one_sheet()
    breached.next_documents = [
        DocumentResponse(b"a" * 1500),
        DocumentResponse(b"b" * 1500),
    ]
    with EsclSimulator(breached, tls_material) as sim:
        first = run(sim, roots)
        assert first.outcome == "quarantined"
        assert first.reason == "too_large"
    retained = [p for p in (roots[1] / "quarantine").rglob("*") if p.is_file()]
    assert sum(p.stat().st_size for p in retained) <= 2048
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        second = run(sim, roots)  # The budget is per job; quarantine bytes do not carry over.
        assert second.outcome == "promoted"
        assert second.reason is None
    assert list((roots[1] / "downloads").iterdir()) == []


def test_single_document_under_budget_is_not_budget_rejected(roots, tls_material, monkeypatch):
    scenario = e1_one_sheet()
    document = scenario.next_documents[0].data
    monkeypatch.setattr(pull_module, "MAX_JOB_BYTES", len(document))
    with EsclSimulator(scenario, tls_material) as sim:
        report = run(sim, roots)
        assert report.outcome == "promoted"
        assert report.reason is None


@pytest.mark.parametrize("quarantine_fails", [False, True])
def test_handover_conflict_quarantined(roots, tls_material, monkeypatch, quarantine_fails):
    identifier = "pr-20261026T000000Z-" + "a" * 16
    monkeypatch.setattr(pull_module, "new_id", lambda: identifier)
    conflict = roots[0] / ("scan-" + identifier)
    conflict.mkdir()
    marker = conflict / "existing"
    marker.write_bytes(b"preserve destination")
    if quarantine_fails:

        def refuse(*args, **kwargs):
            raise CaptureError("quarantine unavailable")

        monkeypatch.setattr(pull_module.Handover, "quarantine_file", refuse)
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        report = run(sim, roots)
        assert sim.requests[-1].method == "DELETE"
    assert marker.read_bytes() == b"preserve destination"
    assert list(roots[0].iterdir()) == [conflict]
    if quarantine_fails:
        assert report.outcome == "failed"
        assert report.reason == "transport_error"
        assert "quarantine unavailable" in report.error
        assert not report.receipt
        assert not report.quarantine_receipts
    else:
        assert report.outcome == "quarantined"
        assert report.reason == "handover_failed"
        assert not list((roots[1] / "downloads").iterdir())
        (receipt,) = report.quarantine_receipts
        assert receipt.reason == "handover_failed"
        assert (roots[1] / receipt.location).read_bytes().startswith(b"%PDF")
        assert (
            json.loads((roots[1] / "receipts" / f"{receipt.id}.quarantined.json").read_text())[
                "reason"
            ]
            == "handover_failed"
        )


def test_processing_core_never_imports_adapter():
    root = Path(__file__).parents[1] / "src" / "iceshelf_capture"
    for path in root.glob("*.py"):
        if path.stem.startswith("escl_") or path.stem in {"models_escl", "cli_escl", "cli"}:
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            names = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""] + [alias.name for alias in node.names]
            assert not any(
                part.startswith("escl_") or part == "models_escl"
                for name in names
                for part in name.split(".")
            ), path
