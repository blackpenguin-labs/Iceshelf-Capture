"""Additional read-only status integrity and bounded-read cases."""

import json
import os

import pytest

from iceshelf_capture import journal, status
from iceshelf_capture.core import apply_plan, create_plan
from iceshelf_capture.journal import Completed, Published, Staged, Started, append_record
from iceshelf_capture.publication import sha256
from iceshelf_capture.status import run_status


def start(output):
    (output / ".spcap").mkdir(parents=True)
    append_record(
        output,
        Started(
            plan_schema="plan/1",
            plan_digest="a" * 64,
            input_sha256=("b" * 64,),
            engine_versions={},
            isolation="limits-only",
            limits={},
            artifacts=("result.pdf", "plan.json", "manifest.json", "COMPLETE"),
        ),
    )


def test_published_missing_is_not_resumable(tmp_path):
    start(tmp_path)
    append_record(tmp_path, Staged(name="result.pdf", sha256="a" * 64, size_bytes=4))
    append_record(tmp_path, Published(name="result.pdf", sha256="a" * 64))
    assert run_status(tmp_path).reason == "hash_mismatch"


def test_no_receipt_with_completed_journal(tmp_path):
    start(tmp_path)
    append_record(tmp_path, Completed(receipt_sha256="a" * 64))
    assert run_status(tmp_path).reason == "complete_invalid"


@pytest.mark.parametrize("target", ["manifest.json", "features.json", "COMPLETE"])
def test_tampered_complete_metadata(source, tmp_path, target):
    output = tmp_path / "run"
    apply_plan(create_plan(source, ((1, 90),)), source, output)
    (output / target).write_bytes(b"{}")
    assert run_status(output).reason == "complete_invalid"


def test_receipt_cannot_omit_or_change_manifest_hash(source, tmp_path):
    output = tmp_path / "run"
    apply_plan(create_plan(source, ((1, 90),)), source, output)
    receipt = json.loads((output / "COMPLETE").read_bytes())
    receipt["output_sha256"] = "a" * 64
    (output / "COMPLETE").write_text(json.dumps(receipt))
    assert run_status(output).reason == "complete_invalid"


def test_json_and_journal_reads_are_bounded(tmp_path, monkeypatch):
    start(tmp_path)
    monkeypatch.setattr(journal, "MAX_JOURNAL_BYTES", 10)
    assert run_status(tmp_path).reason == "journal_invalid"
    monkeypatch.setattr(journal, "MAX_JOURNAL_BYTES", 4 * 1024 * 1024)
    data = b"x" * 11
    (tmp_path / "plan.json").write_bytes(data)
    append_record(tmp_path, Staged(name="plan.json", sha256=sha256(data), size_bytes=11))
    append_record(tmp_path, Published(name="plan.json", sha256=sha256(data)))
    monkeypatch.setattr(status, "MAX_JSON_BYTES", 10)
    assert run_status(tmp_path).reason == "plan_invalid"


def test_unexplained_control_and_store_files(tmp_path):
    start(tmp_path)
    extra = tmp_path / ".spcap" / "extra"
    extra.touch()
    assert run_status(tmp_path).reason == "unexpected_file"
    extra.unlink()
    artifacts = tmp_path / ".spcap" / "artifacts"
    artifacts.mkdir()
    (artifacts / "extra").touch()
    assert run_status(tmp_path).reason == "unexpected_file"


@pytest.mark.parametrize("kind", ["directory", "fifo"])
def test_nonregular_journal_is_invalid_without_blocking(tmp_path, kind):
    start(tmp_path)
    path = tmp_path / ".spcap/journal.jsonl"
    path.unlink()
    if kind == "directory":
        path.mkdir()
    else:
        os.mkfifo(path)
    assert run_status(tmp_path).reason == "journal_invalid"


def test_symlink_journal_is_blocked(tmp_path):
    start(tmp_path)
    journal_file = tmp_path / ".spcap/journal.jsonl"
    target = tmp_path / "elsewhere"
    journal_file.rename(target)
    journal_file.symlink_to(target)
    assert run_status(tmp_path).reason == "journal_invalid"
