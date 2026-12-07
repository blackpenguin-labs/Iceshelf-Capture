"""Journal durability and completion evidence: short writes, pinned names, read-back."""

import json
import shutil

import pytest
from resume_helpers import cli, setup_run

import iceshelf_capture.journal as journal_module
from iceshelf_capture.artifact_store import ArtifactStore
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.journal import (
    Staged,
    Started,
    append_record,
    journal_path,
    read_journal,
)
from iceshelf_capture.status import run_status

START = Started(
    plan_schema="plan/1",
    plan_digest="1" * 64,
    input_sha256=("2" * 64,),
    engine_versions={},
    isolation="limits-only",
    limits={},
    artifacts=("result.pdf", "plan.json", "manifest.json", "COMPLETE"),
)


def test_short_journal_write_is_rolled_back(tmp_path, monkeypatch):
    (tmp_path / ".spcap").mkdir()
    append_record(tmp_path, START)
    size = journal_path(tmp_path).stat().st_size
    real_write = journal_module.os.write
    monkeypatch.setattr(
        journal_module.os, "write", lambda fd, data: real_write(fd, data[: len(data) // 2])
    )
    with pytest.raises(CaptureError, match="incomplete"):
        append_record(tmp_path, Staged(name="result.pdf", sha256="3" * 64, size_bytes=1))
    monkeypatch.undo()
    assert journal_path(tmp_path).stat().st_size == size
    assert read_journal(tmp_path).staged == {}


def test_names_outside_pinned_artifacts_block_status_and_resume(tmp_path):
    paths, plan, out, _ = setup_run(tmp_path, 1)
    assert cli(paths, plan, out, fault="after-started").returncode != 0
    append_record(out, Staged(name="other.pdf", sha256="3" * 64, size_bytes=1))
    with pytest.raises(CaptureError, match="inconsistent"):
        read_journal(out)
    assert run_status(out).state == "blocked"
    resumed = cli(paths, plan, out, resume=True)
    assert resumed.returncode != 0
    assert "Resume blocked" in resumed.stderr


def test_complete_with_journal_requires_evidence_for_every_artifact(tmp_path):
    paths, plan, out, _ = setup_run(tmp_path, 3)
    assert cli(paths, plan, out).returncode == 0
    assert run_status(out).state == "complete"
    lines = journal_path(out).read_text().splitlines()
    # Drop the journal evidence for one output; the receipt alone must not suffice then.
    kept = [line for line in lines if '"name":"result-2.pdf"' not in line]
    journal_path(out).write_text("\n".join(kept) + "\n")
    status = run_status(out)
    assert status.state == "blocked"
    assert status.reason == "complete_invalid"


def test_complete_run_without_journal_is_complete_by_receipt(tmp_path):
    # Runs from before journal/1 have no journal; COMPLETE remains the success boundary.
    paths, plan, out, _ = setup_run(tmp_path, 1)
    assert cli(paths, plan, out).returncode == 0
    shutil.rmtree(out / ".spcap")
    (out / "features.json").unlink()  # Historical runs also predate the feature sidecar.
    assert run_status(out).state == "complete"
    receipt = json.loads((out / "COMPLETE").read_text())
    receipt["output_sha256"] = "0" * 64
    (out / "COMPLETE").write_text(json.dumps(receipt))
    assert run_status(out).state == "blocked"


def test_artifact_read_back_mismatch_never_links_blob(tmp_path, monkeypatch):
    (tmp_path / ".spcap").mkdir()
    store = ArtifactStore(tmp_path)
    monkeypatch.setattr(ArtifactStore, "_sha256_of", staticmethod(lambda path, size: "0" * 64))
    with pytest.raises(CaptureError, match="read-back"):
        store.put(b"observation")
    monkeypatch.undo()
    assert not [p for p in store.path.iterdir() if not p.name.startswith(".blob-")]
    digest = store.put(b"observation")
    assert store.get(digest) == b"observation"
