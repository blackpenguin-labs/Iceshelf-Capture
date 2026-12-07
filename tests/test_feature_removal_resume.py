"""Fresh/adopted output checks and feature-report journal integrity."""

import json
import signal

import pikepdf
import pytest
from pikepdf import Array, Dictionary
from resume_helpers import cli

from iceshelf_capture.batch_compose import create_batch_plan, parse_layout
from iceshelf_capture.execution import apply_plan
from iceshelf_capture.models_features import FeatureReportV5
from iceshelf_capture.planning import create_plan
from iceshelf_capture.status import run_status
from tests.feature_removal_helpers import removal_pdf, snapshot, tamper_pdf_and_journal


def setup(tmp_path, version, *features):
    source = removal_pdf(tmp_path / "source.pdf", *features)
    if version <= 2:
        plan = create_plan(source, ((1, 90),), exclusions=() if version == 2 else None)
        file_name = "result.pdf"
    else:
        schema = "layout/2" if version == 4 else "layout/1"
        layout = parse_layout(
            json.dumps({"schema_version": schema, "outputs": [{"pages": ["1:1", "1:2"]}]}).encode()
        )
        plan = create_batch_plan([source], layout)
        file_name = "result-1.pdf"
    path = tmp_path / "plan.json"
    path.write_text(plan.model_dump_json())
    return [source], path, tmp_path / "run", file_name


@pytest.mark.parametrize("version", [1, 2, 3, 4])
@pytest.mark.parametrize("change", ["outlines", "crop"])
def test_resume_rejects_feature_or_geometry_tampering_with_consistent_journal(
    tmp_path, version, change
):
    paths, plan, output, name = setup(tmp_path, version)
    interrupted = cli(paths, plan, output, fault="after-published-" + name)
    assert interrupted.returncode == -signal.SIGKILL, interrupted.stderr

    def modify(pdf):
        if change == "outlines":
            pdf.Root.Outlines = Dictionary(First=Dictionary(Title="injected"))
        else:
            pdf.pages[0].obj.CropBox = Array([10, 20, 500, 700])

    tamper_pdf_and_journal(output, name, modify)
    before = snapshot(output)
    resumed = cli(paths, plan, output, resume=True)
    assert resumed.returncode != 0
    assert "OUTPUT_INVALID" in resumed.stderr
    assert snapshot(output) == before
    assert not (output / "COMPLETE").exists()


@pytest.mark.parametrize("version", [1, 2, 3, 4])
@pytest.mark.parametrize(
    "boundary", ["after-linked-features.json", "after-published-features.json"]
)
def test_report_is_verified_and_preserved_on_resume(tmp_path, version, boundary):
    paths, plan, output, _ = setup(tmp_path, version, "pdfa_attribute", "outlines")
    interrupted = cli(paths, plan, output, fault=boundary)
    assert interrupted.returncode == -signal.SIGKILL, interrupted.stderr
    data = (output / "features.json").read_bytes()
    report = FeatureReportV5.model_validate_json(data)
    assert report.removed
    inode = (output / "features.json").stat().st_ino
    resumed = cli(paths, plan, output, resume=True)
    assert resumed.returncode == 0, resumed.stderr
    assert (output / "features.json").read_bytes() == data
    assert (output / "features.json").stat().st_ino == inode
    assert run_status(output).state == "complete"


@pytest.mark.parametrize("version", [1, 2, 3, 4])
def test_older_started_identity_is_blocked_before_changes(tmp_path, version):
    paths, plan, output, _ = setup(tmp_path, version)
    assert cli(paths, plan, output, fault="after-started").returncode == -signal.SIGKILL
    path = output / ".spcap" / "journal.jsonl"
    started = json.loads(path.read_bytes())
    started["artifacts"].remove("features.json")
    path.write_text(json.dumps(started) + "\n")
    before = snapshot(output)
    resumed = cli(paths, plan, output, resume=True)
    assert resumed.returncode != 0
    assert "Resume blocked: run identity differs from started." in resumed.stderr
    assert snapshot(output) == before


@pytest.mark.parametrize("kind", ["missing", "bad_digest", "no_evidence", "no_journal"])
def test_feature_report_requires_bound_journal_evidence(tmp_path, kind):
    paths, plan_file, output, _ = setup(tmp_path, 1)
    assert cli(paths, plan_file, output).returncode == 0
    report = output / "features.json"
    if kind == "missing":
        report.unlink()
    elif kind == "bad_digest":
        value = json.loads(report.read_bytes())
        value["plan_digest"] = "0" * 64
        report.write_text(json.dumps(value))
    elif kind == "no_evidence":
        path = output / ".spcap" / "journal.jsonl"
        path.write_bytes(
            b"".join(
                line
                for line in path.read_bytes().splitlines(keepends=True)
                if b'"name":"features.json"' not in line
            )
        )
    else:
        import shutil

        shutil.rmtree(output / ".spcap")
    assert run_status(output).reason == "complete_invalid"


def test_fresh_verification_rejects_injected_catalog(tmp_path, monkeypatch):
    from iceshelf_capture import execution
    from iceshelf_capture.errors import IsolationError

    source = removal_pdf(tmp_path / "source.pdf")
    plan = create_plan(source, exclusions=())
    original = execution.run_worker

    def tamper(request, **kwargs):
        response = original(request, **kwargs)
        if request.operation == "transform":
            path = tmp_path / "tampered.pdf"
            with pikepdf.open(request.output_path) as pdf:
                pdf.Root.Outlines = Dictionary(First=Dictionary(Title="injected"))
                pdf.save(path)
            from pathlib import Path

            Path(request.output_path).write_bytes(path.read_bytes())
        return response

    monkeypatch.setattr(execution, "run_worker", tamper)
    with pytest.raises(IsolationError, match="OUTPUT_INVALID"):
        apply_plan(plan, source, tmp_path / "run")
    assert not (tmp_path / "run" / "COMPLETE").exists()


def test_resume_rejects_a_consistently_hashed_false_feature_report(tmp_path):
    from iceshelf_capture.publication import sha256

    paths, plan, output, _ = setup(tmp_path, 2, "metadata")
    assert (
        cli(paths, plan, output, fault="after-published-features.json").returncode
        == -signal.SIGKILL
    )
    report_path = output / "features.json"
    report = json.loads(report_path.read_bytes())
    report["removed"] = []
    data = json.dumps(report).encode()
    report_path.write_bytes(data)
    path = output / ".spcap" / "journal.jsonl"
    records = [json.loads(line) for line in path.read_text().splitlines()]
    for record in records:
        if record.get("name") == "features.json":
            record["sha256"] = sha256(data)
            if record["event"] == "staged":
                record["size_bytes"] = len(data)
    path.write_text("".join(json.dumps(record) + "\n" for record in records))
    before = snapshot(output)
    resumed = cli(paths, plan, output, resume=True)
    assert "OUTPUT_INVALID" in resumed.stderr
    assert resumed.returncode != 0
    assert snapshot(output) == before


def test_worker_removal_claim_must_match_the_source_mapping(tmp_path, monkeypatch):
    from iceshelf_capture import execution
    from iceshelf_capture.errors import IsolationError

    source = removal_pdf(tmp_path / "source.pdf", "struct_parents")
    plan = create_plan(source, exclusions=())
    original = execution.run_worker

    def omit_cleanup_evidence(request, **kwargs):
        response = original(request, **kwargs)
        if request.operation == "transform":
            return response.model_copy(
                update={"result": response.result.model_copy(update={"removed": ()})}
            )
        return response

    monkeypatch.setattr(execution, "run_worker", omit_cleanup_evidence)
    with pytest.raises(IsolationError, match="OUTPUT_INVALID"):
        apply_plan(plan, source, tmp_path / "run")
    assert not (tmp_path / "run" / "COMPLETE").exists()
