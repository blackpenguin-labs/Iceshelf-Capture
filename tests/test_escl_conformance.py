"""Producer conformance and end-to-end neutral-consumer replay for eSCL (#191)."""

from __future__ import annotations

import json
from pathlib import Path

import pypdfium2 as pdfium
import pytest
from test_processing import independent_contents

from examples import neutral_consumer
from iceshelf_capture import limits
from iceshelf_capture.escl_protocol import ScanRegion
from iceshelf_capture.escl_pull import escl_pull
from iceshelf_capture.ingest import ingest_once
from iceshelf_capture.intake_store import list_intakes
from iceshelf_capture.publication import sha256
from tests.escl_sim import (
    DocumentResponse,
    EsclSimulator,
    Scenario,
    TimelineStep,
    e1_one_sheet,
)
from tests.escl_sim_scenarios import duplex_ordered_stack, mixed_and_long_pages_stack
from tests.escl_sim_types import labeled_duplex_pdf


@pytest.fixture
def roots(tmp_path: Path) -> tuple[Path, Path]:
    spool, state = tmp_path / "spool", tmp_path / "state"
    spool.mkdir()
    state.mkdir(mode=0o700)
    return spool, state


def pull(sim: EsclSimulator, roots: tuple[Path, Path], **kwargs):
    return escl_pull(
        sim.url,
        *roots,
        pin=sim.tls.fingerprint_sha256,
        mode=limits.DEFAULT_MODE,
        poll_interval=0.005,
        **kwargs,
    )


def ingest_and_consume(
    spool: Path, store: Path, workdir: Path, expected_sha256: str
) -> tuple[Path, dict]:
    ingest = ingest_once(spool, store, min_age=0)
    assert len(ingest.secured) == 1
    assert len(ingest.acknowledged) == 1
    assert not ingest.waiting and not ingest.blocked and not ingest.unacknowledged

    (intake,) = list_intakes(store)
    assert intake.state == "acknowledged"
    assert intake.files[0].sha256 == expected_sha256
    original = store / "originals" / expected_sha256
    assert sha256(original.read_bytes()) == expected_sha256

    workdir.mkdir()
    report = neutral_consumer.run(original, workdir, isolation=limits.DEFAULT_MODE)
    assert report["processing"] == "applied"
    assert report["acknowledgement"] == "recorded"
    assert report["original_unchanged"] is True
    assert sha256(original.read_bytes()) == expected_sha256
    ack = json.loads((workdir / "acknowledged" / f"{report['plan_digest']}.json").read_bytes())
    assert ack["source_sha256"] == expected_sha256
    return original, report


def test_duplex_order_preserves_hashes_and_accounting_through_neutral_consumer(
    roots: tuple[Path, Path], tls_material, tmp_path: Path
) -> None:
    scenario = duplex_ordered_stack(sheets=3)
    delivered = scenario.next_documents[0].data
    expected_sha = sha256(delivered)

    with EsclSimulator(scenario, tls_material) as sim:
        report = pull(sim, roots, duplex=True)
        assert report.outcome == "promoted", report
        assert report.job_state == "Completed"
        assert report.images_completed == 6
        assert report.receipt is not None
        assert report.receipt.page_count == 6
        assert report.receipt.sha256 == expected_sha
        assert sim.scan_settings is not None
        assert sim.scan_settings.duplex is True
        assert sim.requests[-1].method == "DELETE"

    batch = roots[0] / report.receipt.location
    manifest = json.loads((batch / "intake.json").read_bytes())
    assert manifest["files"][0]["sha256"] == expected_sha

    original, consumer = ingest_and_consume(
        roots[0], tmp_path / "store", tmp_path / "host", expected_sha
    )
    texts, rotations = independent_contents(original)
    assert [t.strip() for t in texts] == ["S1-F", "S1-B", "S2-F", "S2-B", "S3-F", "S3-B"]
    assert rotations == [0] * 6

    assert consumer["accounting"] == {
        "source_pages": 6,
        "output_occurrences": 6,
        "explicit_copies": 1,
        "excluded": 1,
    }
    (doc_sha,) = consumer["documents"]
    out_texts, out_rotations = independent_contents(tmp_path / "host/store" / f"{doc_sha}.pdf")
    assert [t.strip() for t in out_texts] == ["S1-F", "S2-F", "S2-B", "S3-F", "S3-B", "S1-F"]
    assert out_rotations == [0] * 6


def test_blank_backs_retained_and_accounted_end_to_end(
    roots: tuple[Path, Path], tls_material, tmp_path: Path
) -> None:
    scenario = duplex_ordered_stack(sheets=3, blank_backs={1, 2})
    delivered = scenario.next_documents[0].data
    expected_sha = sha256(delivered)

    with EsclSimulator(scenario, tls_material) as sim:
        report = pull(sim, roots, duplex=True)
        assert report.outcome == "promoted", report
        assert report.images_completed == 6
        assert report.receipt is not None
        assert report.receipt.page_count == 6
        assert report.receipt.sha256 == expected_sha
        assert sim.requests[-1].method == "DELETE"

    original, consumer = ingest_and_consume(
        roots[0], tmp_path / "store", tmp_path / "host", expected_sha
    )
    texts, rotations = independent_contents(original)
    assert [t.strip() for t in texts] == ["S1-F", "", "S2-F", "", "S3-F", "S3-B"]
    assert rotations == [0] * 6
    assert consumer["accounting"] == {
        "source_pages": 6,
        "output_occurrences": 6,
        "explicit_copies": 1,
        "excluded": 1,
    }


def test_silently_dropped_blank_back_with_mismatched_images_completed_quarantined(
    roots: tuple[Path, Path], tls_material
) -> None:
    pdf_5_pages = labeled_duplex_pdf(
        [
            ("S1-F", (595.28, 841.89)),
            ("S2-F", (595.28, 841.89)),
            (None, (595.28, 841.89)),
            ("S3-F", (595.28, 841.89)),
            ("S3-B", (595.28, 841.89)),
        ]
    )
    scenario = Scenario(
        timeline=[
            TimelineStep("Processing", 6, "ScannerAdfProcessing", pwg_state="Processing"),
            TimelineStep("Completed", 6, "ScannerAdfEmpty", pwg_state="Idle", after_documents=1),
        ],
        next_documents=[DocumentResponse(data=pdf_5_pages)],
    )
    with EsclSimulator(scenario, tls_material) as sim:
        report = pull(sim, roots, duplex=True)
        assert report.outcome == "quarantined"
        assert report.reason == "image_count_mismatch"
        assert report.receipt is None
        assert len(report.quarantine_receipts) == 1
        assert sim.requests[-1].method == "DELETE"
    assert not list(roots[0].iterdir())


def test_mixed_and_long_pages_within_profile_preserved_end_to_end(
    roots: tuple[Path, Path], tls_material, tmp_path: Path
) -> None:
    scenario = mixed_and_long_pages_stack()
    delivered = scenario.next_documents[0].data
    expected_sha = sha256(delivered)
    long_region = ScanRegion(width=2480, height=7016)

    with EsclSimulator(scenario, tls_material) as sim:
        report = pull(sim, roots, region=long_region)
        assert report.outcome == "promoted", report
        assert report.receipt is not None
        assert report.receipt.page_count == 3
        assert report.receipt.sha256 == expected_sha
        assert sim.scan_settings is not None
        assert sim.scan_settings.region == (2480, 7016, 0, 0)
        assert sim.requests[-1].method == "DELETE"

    original, consumer = ingest_and_consume(
        roots[0], tmp_path / "store", tmp_path / "host", expected_sha
    )
    with pdfium.PdfDocument(original) as pdf:
        sizes = [pdf[i].get_size() for i in range(len(pdf))]
    assert sizes[0] == pytest.approx((595.28, 841.89), abs=0.5)
    assert sizes[1] == pytest.approx((419.53, 595.28), abs=0.5)
    assert sizes[2] == pytest.approx((595.28, 1683.78), abs=0.5)

    (doc_sha,) = consumer["documents"]
    with pdfium.PdfDocument(tmp_path / "host/store" / f"{doc_sha}.pdf") as pdf:
        out_sizes = [pdf[i].get_size() for i in range(len(pdf))]
    assert out_sizes[0] == pytest.approx((595.28, 841.89), abs=0.5)
    assert out_sizes[1] == pytest.approx((595.28, 1683.78), abs=0.5)
    assert out_sizes[2] == pytest.approx((595.28, 841.89), abs=0.5)
    assert consumer["accounting"] == {
        "source_pages": 3,
        "output_occurrences": 3,
        "explicit_copies": 1,
        "excluded": 1,
    }


def test_duplicate_delivery_across_jobs_and_within_one_job(
    roots: tuple[Path, Path], tls_material, tmp_path: Path
) -> None:
    same_pdf = labeled_duplex_pdf([("DUP-1", (595.28, 841.89))])
    expected_sha = sha256(same_pdf)

    # 1. Duplicate delivery inside one job (same bytes served twice) is quarantined.
    dup_one_job = Scenario(
        timeline=[
            TimelineStep("Processing", 1, "ScannerAdfProcessing", pwg_state="Processing"),
            TimelineStep("Completed", 2, "ScannerAdfEmpty", pwg_state="Idle", after_documents=2),
        ],
        next_documents=[DocumentResponse(same_pdf), DocumentResponse(same_pdf)],
    )
    with EsclSimulator(dup_one_job, tls_material) as sim:
        report = pull(sim, roots)
        assert report.outcome == "quarantined"
        assert report.reason == "document_count"
        assert report.receipt is None
        assert len(report.quarantine_receipts) == 2
        assert sim.requests[-1].method == "DELETE"
    assert not list(roots[0].iterdir())

    # 2. Same bytes delivered across two consecutive jobs produce two distinct batches and
    #    two distinct intake records sharing one content-addressed original without overwrite.
    store = tmp_path / "store"
    for _ in range(2):
        one_job = Scenario(
            timeline=[
                TimelineStep("Processing", 1, "ScannerAdfProcessing", pwg_state="Processing"),
                TimelineStep(
                    "Completed", 1, "ScannerAdfEmpty", pwg_state="Idle", after_documents=1
                ),
            ],
            next_documents=[DocumentResponse(same_pdf)],
        )
        with EsclSimulator(one_job, tls_material) as sim:
            report = pull(sim, roots)
            assert report.outcome == "promoted"
            assert report.receipt is not None
            assert report.receipt.sha256 == expected_sha
        ingest = ingest_once(roots[0], store, min_age=0)
        assert len(ingest.acknowledged) == 1

    intakes = list_intakes(store)
    assert len(intakes) == 2
    assert intakes[0].intake_id != intakes[1].intake_id
    assert intakes[0].spool_name != intakes[1].spool_name
    assert [item.files[0].sha256 for item in intakes] == [expected_sha, expected_sha]
    # Originals hold the one shared PDF blob plus the two distinct intake.json manifests.
    records = [
        json.loads((store / "intakes" / f"{item.intake_id}.json").read_bytes()) for item in intakes
    ]
    expected_originals = {expected_sha, *(rec["marker_sha256"] for rec in records)}
    assert {p.name for p in (store / "originals").iterdir()} == expected_originals
    assert sha256((store / "originals" / expected_sha).read_bytes()) == expected_sha


@pytest.mark.parametrize("delete_status", [200, 202, 204, 404])
def test_job_cleanup_accepts_standard_delete_statuses(
    roots: tuple[Path, Path], tls_material, delete_status: int
) -> None:
    scenario = e1_one_sheet()
    scenario.delete_status = delete_status
    with EsclSimulator(scenario, tls_material) as sim:
        report = pull(sim, roots)
        assert report.outcome == "promoted", report
        job_path = sim.job_url.removeprefix(sim.url)
        deletes = [r for r in sim.requests if r.method == "DELETE"]
        assert len(deletes) == 1
        assert deletes[0].path == job_path
