"""The reference consumer of docs/consumer-contract.md, with independent result checks (#186)."""

import json
import signal
from pathlib import Path

import pikepdf
import pypdfium2 as pdfium
import pytest
from batch_helpers import make_input
from resume_helpers import cli, snapshot
from test_processing import independent_contents

from examples import neutral_consumer
from iceshelf_capture import limits, pdf_io
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.diagnostics import error_report
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.publication import sha256
from iceshelf_capture.status import run_status


def start(source: Path, workdir: Path) -> dict:
    workdir.mkdir(exist_ok=True)  # the host's own directory; a start does not create it
    return neutral_consumer.run(source, workdir, isolation=limits.DEFAULT_MODE)


def files(workdir: Path) -> list[str]:
    return sorted(str(p.relative_to(workdir)) for p in workdir.rglob("*") if p.is_file())


def test_the_job_is_published_once_with_every_page_accounted_for(source, tmp_path):
    original = source.read_bytes()
    report = start(source, tmp_path / "host")
    assert report["processing"] == "applied" and report["acknowledgement"] == "recorded"
    assert report["accounting"] == {
        "source_pages": 3,
        "output_occurrences": 3,
        "explicit_copies": 1,
        "excluded": 1,
    }
    assert source.read_bytes() == original

    run = tmp_path / "host/job/run"
    receipt = json.loads((run / "COMPLETE").read_bytes())
    manifest = json.loads((run / "manifest.json").read_bytes())
    (document,) = report["documents"]
    stored = tmp_path / "host/store" / f"{document}.pdf"
    assert receipt["outputs"] == [{"file_name": "result-1.pdf", "sha256": document}]
    assert sha256(stored.read_bytes()) == document == sha256((run / "result-1.pdf").read_bytes())
    assert receipt["manifest_sha256"] == sha256((run / "manifest.json").read_bytes())
    assert manifest["inputs"][0]["source"]["sha256"] == sha256(original)

    # Independent reader: page identity, order, rotation, and size of the published document.
    texts, rotations = independent_contents(stored)
    assert [text.strip() for text in texts] == [
        "SYNTHETIC PAGE 1",
        "SYNTHETIC PAGE 3",
        "SYNTHETIC PAGE 1",
    ]
    assert rotations == [0, 0, 0]
    with pdfium.PdfDocument(stored) as pdf:
        assert [pdf[index].get_size() for index in range(len(pdf))] == [(300.0, 400.0)] * 3

    pages = manifest["outputs"][0]["pages"]
    assert [page["source_page_id"] for page in pages] == [
        "input-1:page:1",
        "input-1:page:3",
        "input-1:page:1",
    ]
    assert [page["occurrence_id"] for page in pages] == [
        "output-1:page:1",
        "output-1:page:2",
        "output-1:page:3",
    ]
    assert [page["is_copy"] for page in pages] == [False, False, True]
    assert manifest["excluded"] == [
        {
            "source_page_id": "input-1:page:2",
            "input_id": "input-1",
            "source_page_number": 2,
            "reason": neutral_consumer.EXCLUSION_REASON,
        }
    ]
    acknowledgement = json.loads(
        (tmp_path / "host/acknowledged" / f"{report['plan_digest']}.json").read_bytes()
    )
    assert acknowledgement["documents"] == [document]
    assert acknowledgement["source_sha256"] == sha256(original)


def test_a_second_start_keeps_the_run_and_the_publication(source, tmp_path):
    workdir = tmp_path / "host"
    first = start(source, workdir)
    before = snapshot(workdir)
    second = start(source, workdir)
    assert second["processing"] == "kept" and second["acknowledgement"] == "kept"
    assert second["documents"] == first["documents"]
    assert snapshot(workdir) == before


def test_a_changed_source_rejects_the_stored_plan(source, tmp_path):
    workdir = tmp_path / "host"
    neutral_consumer.accept(source, workdir / "job", limits.DEFAULT_MODE)
    make_input(source.with_name("other.pdf"), "X", count=3).replace(source)
    with pytest.raises(CaptureError) as stale:
        start(source, workdir)
    assert stale.value.code == "PLAN_STALE"
    assert files(workdir) == ["job/plan.json"]


def test_an_edited_plan_is_rejected(source, tmp_path):
    workdir = tmp_path / "host"
    neutral_consumer.accept(source, workdir / "job", limits.DEFAULT_MODE)
    plan = workdir / "job/plan.json"
    edited = json.loads(plan.read_bytes())
    edited["exclusions"][0]["reason"] = "another reason"
    plan.write_text(json.dumps(edited))
    with pytest.raises(CaptureError, match="digest") as invalid:
        start(source, workdir)
    assert invalid.value.code == "PLAN_INVALID"
    assert files(workdir) == ["job/plan.json"]


def test_an_encrypted_source_is_rejected_with_a_stable_code(source, tmp_path, capsys):
    locked = tmp_path / "locked.pdf"
    with pikepdf.open(source) as pdf:
        pdf.save(locked, encryption=pikepdf.Encryption(owner="owner", user="user"))
    workdir = tmp_path / "host"
    workdir.mkdir()
    status = neutral_consumer.main([str(locked), str(workdir), "--isolation", limits.DEFAULT_MODE])
    assert status == 1
    assert json.loads(capsys.readouterr().out) == {
        "outcome": "rejected",
        "stage": "accept",
        "code": "INPUT_REJECTED",
        "action": "correct",
        "context": {},
    }
    assert files(workdir) == []


@pytest.mark.parametrize("payload", [b"", b"x" * 9])
def test_source_size_is_checked_before_any_host_write(tmp_path, monkeypatch, capsys, payload):
    monkeypatch.setattr(pdf_io, "MAX_INPUT_BYTES", 8)
    source = tmp_path / "source.pdf"
    source.write_bytes(payload)
    workdir = tmp_path / "host"
    temporary = workdir / "job" / ".spdf-ab12cd_3"
    temporary.parent.mkdir(parents=True)
    temporary.write_bytes(b"unfinished host write")
    before = snapshot(workdir)

    assert neutral_consumer.main([str(source), str(workdir)]) == 1
    assert json.loads(capsys.readouterr().out) == {
        "outcome": "rejected",
        "stage": "accept",
        "code": "INPUT_REJECTED",
        "action": "correct",
        "context": {},
    }
    assert snapshot(workdir) == before and source.read_bytes() == payload


def test_regular_source_symlink_uses_bounded_reads_through_publication(
    source, tmp_path, monkeypatch
):
    link = tmp_path / "linked.pdf"
    link.symlink_to(source)
    expected = sha256(source.read_bytes())
    read_bytes = Path.read_bytes

    def read_host_file(path):
        assert path != link, "the original must be hashed by bounded reads"
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", read_host_file)
    report = start(link, tmp_path / "host")
    (record,) = (tmp_path / "host/acknowledged").iterdir()
    assert report["original_unchanged"] and link.is_symlink()
    assert json.loads(record.read_bytes())["source_sha256"] == expected


def test_source_growth_before_publication_preserves_the_receipt_for_retry(
    source, tmp_path, monkeypatch, capsys
):
    workdir = tmp_path / "host"
    workdir.mkdir()
    original = source.read_bytes()
    check = neutral_consumer.check_publication

    def grow_source(*args):
        publication = check(*args)
        with source.open("ab") as stream:
            stream.write(b"x")
        return publication

    with monkeypatch.context() as patch:
        patch.setattr(pdf_io, "MAX_INPUT_BYTES", len(original))
        patch.setattr(neutral_consumer, "check_publication", grow_source)
        arguments = [str(source), str(workdir), "--isolation", limits.DEFAULT_MODE]
        assert neutral_consumer.main(arguments) == 1

    assert json.loads(capsys.readouterr().out) == {
        "outcome": "rejected",
        "stage": "publish",
        "code": "INPUT_REJECTED",
        "action": "correct",
        "context": {},
    }
    run = workdir / "job/run"
    assert run_status(run).state == "complete"
    assert not (workdir / "store").exists() and not (workdir / "acknowledged").exists()
    before = snapshot(run)
    source.write_bytes(original)
    report = start(source, workdir)
    assert (report["processing"], report["acknowledgement"]) == ("kept", "recorded")
    assert snapshot(run) == before


def test_a_missing_source_is_reported_without_its_path(tmp_path, capsys):
    workdir = tmp_path / "host"
    workdir.mkdir()
    missing = tmp_path / "private-client.pdf"
    status = neutral_consumer.main([str(missing), str(workdir), "--isolation", limits.DEFAULT_MODE])
    output = capsys.readouterr()
    assert status == 1
    assert json.loads(output.out) == {
        "outcome": "failed",
        "stage": "accept",
        "code": "IO_ERROR",
        "action": "operator",
        "context": {"errno": "ENOENT"},
    }
    assert "private-client" not in output.out + output.err
    assert files(workdir) == []


def test_an_interrupted_run_is_resumed_and_published_once(source, tmp_path):
    workdir = tmp_path / "host"
    job = workdir / "job"
    neutral_consumer.accept(source, job, limits.DEFAULT_MODE)
    killed = cli([source], job / "plan.json", job / "run", fault="after-published-result-1.pdf")
    assert killed.returncode == -signal.SIGKILL, killed.stderr
    assert not (job / "run/COMPLETE").exists()
    assert run_status(job / "run").state == "resumable"

    report = start(source, workdir)
    assert report["processing"] == "resumed" and report["acknowledgement"] == "recorded"
    assert run_status(job / "run").state == "complete"
    assert [path.name for path in (workdir / "store").iterdir()] == [
        f"{report['documents'][0]}.pdf"
    ]


def test_an_interrupted_publication_is_completed_on_the_next_start(source, tmp_path):
    """A host crash between the receipt and the acknowledgement loses and duplicates nothing."""
    workdir = tmp_path / "host"
    report = start(source, workdir)
    (document,) = report["documents"]
    stored = workdir / "store" / f"{document}.pdf"
    stored.unlink()
    (workdir / "store" / f".{document}.tmp").write_bytes(b"partial")
    (workdir / "acknowledged" / f"{report['plan_digest']}.json").unlink()

    again = start(source, workdir)
    assert again["processing"] == "kept" and again["acknowledgement"] == "recorded"
    assert sha256(stored.read_bytes()) == document
    assert [path.name for path in (workdir / "store").iterdir()] == [stored.name]


def test_a_stored_document_that_differs_from_the_receipt_stops_the_host(source, tmp_path):
    workdir = tmp_path / "host"
    report = start(source, workdir)
    stored = workdir / "store" / f"{report['documents'][0]}.pdf"
    stored.write_bytes(b"replaced")
    with pytest.raises(neutral_consumer.HostError, match="stored document differs"):
        start(source, workdir)
    assert stored.read_bytes() == b"replaced"


def test_a_blocked_run_stops_without_publication(source, tmp_path):
    workdir = tmp_path / "host"
    job = workdir / "job"
    plan = neutral_consumer.accept(source, job, limits.DEFAULT_MODE)
    neutral_consumer.process(source, job, plan, limits.DEFAULT_MODE)
    (job / "run/unexpected.txt").write_text("not an artifact")
    assert run_status(job / "run").state == "blocked"
    with pytest.raises(neutral_consumer.HostError, match="blocked: unexpected_file"):
        start(source, workdir)
    assert not (workdir / "store").exists() and not (workdir / "acknowledged").exists()


@pytest.mark.parametrize(
    "resume,error,code",
    [(False, FileExistsError, "OUTPUT_EXISTS"), (True, CaptureError, "RUN_COMPLETE")],
)
def test_a_completed_run_cannot_be_applied_again(source, tmp_path, resume, error, code):
    """The exception types differ; both have a code whose action is to read the run status."""
    workdir = tmp_path / "host"
    start(source, workdir)
    run = workdir / "job/run"
    before = snapshot(run)
    plan = neutral_consumer.read_plan(workdir / "job")
    with pytest.raises(error) as refused:
        apply_batch_plan(plan, [source], run, isolation=limits.DEFAULT_MODE, resume=resume)
    report = error_report(refused.value)
    assert (report.code, report.action) == (code, "recover")
    assert snapshot(run) == before
    assert run_status(run).state == "complete"


def test_main_reports_one_line_without_document_text(source, tmp_path, capsys):
    workdir = tmp_path / "host"
    workdir.mkdir()
    status = neutral_consumer.main([str(source), str(workdir), "--isolation", limits.DEFAULT_MODE])
    output = capsys.readouterr().out
    assert status == 0
    assert len(output.splitlines()) == 1
    assert json.loads(output)["outcome"] == "published"
    assert "SYNTHETIC" not in output
