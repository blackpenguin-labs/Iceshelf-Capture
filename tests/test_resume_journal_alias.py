"""Resume and journal writes must not mutate hard-linked snapshots."""

import os
import shutil
import signal

import pytest
from resume_helpers import assert_complete, cli, setup_run, snapshot

from iceshelf_capture.errors import CaptureError
from iceshelf_capture.journal import Completed, append_record
from iceshelf_capture.status import run_status


def interrupted(tmp_path):
    paths, plan, out, expected = setup_run(tmp_path, 1)
    result = cli(paths, plan, out, fault="after-published-result.pdf")
    assert result.returncode == -signal.SIGKILL, result.stderr
    journal = out / ".spcap/journal.jsonl"
    with journal.open("ab") as stream:
        stream.write(b'{"event":')
    (out / "COMPLETE.tmp").write_bytes(b"leftover")
    return paths, plan, out, expected


def test_hardlinked_snapshot_blocks_resume(tmp_path):
    paths, plan, out, _ = interrupted(tmp_path)
    backup = tmp_path / "backup"
    shutil.copytree(out, backup, copy_function=os.link)
    assert (out / ".spcap/journal.jsonl").stat().st_nlink == 2
    assert run_status(backup).state == "resumable"
    before = snapshot(out)
    backup_before = snapshot(backup)
    result = cli(paths, plan, out, resume=True)
    assert result.returncode != 0, result.stderr
    assert snapshot(out) == before
    assert snapshot(backup) == backup_before
    assert run_status(backup).state == "resumable"


def test_unlinked_journal_resumes(tmp_path):
    paths, plan, out, expected = interrupted(tmp_path)
    backup = tmp_path / "backup"
    shutil.copytree(out, backup, copy_function=os.link)
    (backup / ".spcap/journal.jsonl").unlink()
    result = cli(paths, plan, out, resume=True)
    assert result.returncode == 0, result.stderr
    assert_complete(out, expected)


def test_append_rejects_hardlinked_journal(tmp_path):
    _, _, out, _ = interrupted(tmp_path)
    journal = out / ".spcap/journal.jsonl"
    alias = tmp_path / "journal-backup"
    os.link(journal, alias)
    before = journal.read_bytes()
    with pytest.raises(CaptureError):
        append_record(out, Completed(receipt_sha256="0" * 64))
    assert journal.read_bytes() == alias.read_bytes() == before
