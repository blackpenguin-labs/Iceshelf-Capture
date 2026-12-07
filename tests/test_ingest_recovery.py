"""Crash recovery for intake: SIGKILL at each fault point, then a normal rerun."""

import json
import os
import signal

import pytest
from intake_helpers import PDF, ingest, make_dirs, put, put_batch, run_cli, store_files

from iceshelf_capture.intake_store import IntakeStore, list_intakes
from iceshelf_capture.publication import sha256

FAULTS = ["ingest-after-original", "ingest-after-record", "ingest-after-move"]


def deliver(spool, kind):
    if kind == "single":
        put(spool, "scan.pdf")
        return {"scan.pdf": PDF}
    files = {"p1.pdf": PDF + b"1", "p2.pdf": PDF + b"2"}
    put_batch(spool, "batch", files)
    return files


def assert_secured_once(spool, store, files):
    (status,) = list_intakes(store)
    assert status.state == "acknowledged"
    assert [f.name for f in status.files] == list(files)
    assert store_files(store, "intakes") == [
        f"{status.intake_id}.ack.json",
        f"{status.intake_id}.json",
    ]
    assert {sha256(d) for d in files.values()} <= set(store_files(store, "originals"))
    assert store_files(store, "staging") == []
    moved = spool / "acknowledged" / status.intake_id
    for name, data in files.items():
        assert (moved / name).read_bytes() == data
    assert [p.name for p in spool.iterdir() if not p.name.startswith(".")] == ["acknowledged"]
    return status


@pytest.mark.parametrize("kind", ["single", "batch"])
@pytest.mark.parametrize("fault", FAULTS)
def test_rerun_after_sigkill_yields_one_record_and_one_ack(tmp_path, fault, kind):
    spool, store = make_dirs(tmp_path)
    files = deliver(spool, kind)
    killed = run_cli(spool, store, fault=fault)
    assert killed.returncode == -signal.SIGKILL, killed.stderr
    before = list_intakes(store)
    assert len(before) == (0 if fault == "ingest-after-original" else 1)
    assert all(item.state == "secured" for item in before)
    rerun = run_cli(spool, store)
    assert rerun.returncode == 0, rerun.stderr
    report = json.loads(rerun.stdout)
    assert len(report["acknowledged"]) == 1 and report["unacknowledged"] == []
    # A record published before the crash is reused (and reported), never duplicated; after
    # the move only the acknowledgement is missing.
    assert (len(report["secured"]) == 1) == (fault != "ingest-after-move")
    status = assert_secured_once(spool, store, files)
    if before:
        assert status.intake_id == before[0].intake_id
    again = json.loads(run_cli(spool, store).stdout)
    assert again["secured"] == again["acknowledged"] == []
    assert len(list_intakes(store)) == 1


def test_crash_between_link_and_unlink_is_finished(tmp_path):
    spool, store = make_dirs(tmp_path)
    source = put(spool, "scan.pdf")
    assert run_cli(spool, store, fault="ingest-after-record").returncode == -signal.SIGKILL
    (status,) = list_intakes(store)
    target = spool / "acknowledged" / status.intake_id
    target.mkdir(parents=True)
    os.link(source, target / "scan.pdf")
    report = ingest(spool, store)
    assert [e.intake_id for e in report.acknowledged] == [status.intake_id]
    assert report.secured == ()
    assert_secured_once(spool, store, {"scan.pdf": PDF})


def test_move_without_ack_is_recovered_without_a_new_intake(tmp_path):
    spool, store = make_dirs(tmp_path)
    files = deliver(spool, "batch")
    assert run_cli(spool, store, fault="ingest-after-record").returncode == -signal.SIGKILL
    (status,) = list_intakes(store)
    (spool / "acknowledged").mkdir()
    os.rename(spool / "batch", spool / "acknowledged" / status.intake_id)
    report = ingest(spool, store)
    assert report.secured == () and len(report.acknowledged) == 1
    assert_secured_once(spool, store, files)


def test_modified_moved_files_are_not_acknowledged(tmp_path):
    spool, store = make_dirs(tmp_path)
    deliver(spool, "single")
    assert run_cli(spool, store, fault="ingest-after-move").returncode == -signal.SIGKILL
    (status,) = list_intakes(store)
    (spool / "acknowledged" / status.intake_id / "scan.pdf").write_bytes(b"tampered")
    report = ingest(spool, store)
    assert report.acknowledged == () and report.unacknowledged == (status.intake_id,)


def test_ack_without_record_is_an_inconsistent_store(tmp_path):
    spool, store = make_dirs(tmp_path)
    put(spool, "scan.pdf")
    ingest(spool, store)
    (status,) = list_intakes(store)
    (store / "intakes" / f"{status.intake_id}.json").unlink()
    with pytest.raises(ValueError, match="inconsistent"):
        ingest(spool, store)


def test_unfinished_record_temporary_is_removed(tmp_path):
    spool, store = make_dirs(tmp_path)
    ingest(spool, store)
    leftover = store / "intakes" / ".spdf-leftover"
    leftover.write_bytes(b"{")
    ingest(spool, store)
    assert not leftover.exists() and IntakeStore.open_existing(store).unacknowledged_ids() == ()
