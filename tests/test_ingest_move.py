"""Acknowledgement move races: a producer replaces the source while it is being moved."""

import os
import signal

import pytest
from intake_helpers import PDF, ingest, make_dirs, put, put_batch, run_cli

from iceshelf_capture import fs_linux, intake_move, intake_spool
from iceshelf_capture.ingest import fsync_directory
from iceshelf_capture.intake_store import IntakeStore, list_intakes
from tests.prerequisite_helpers import skip_or_fail

NEW = PDF + b"replacement"
HIDDEN = ".spcap-moving-"


def unavailable(*args, **kwargs):
    raise fs_linux.RenameNoReplaceUnavailable


@pytest.fixture(params=["renameat2", "fallback"])
def mode(request, monkeypatch, tmp_path):
    if request.param == "fallback":
        monkeypatch.setattr(fs_linux, "rename_noreplace", unavailable)
    else:
        (tmp_path / "a").write_bytes(b"x")
        try:
            fs_linux.rename_noreplace(
                "a",
                "b",
                src_dir_fd=os.open(tmp_path, os.O_RDONLY),
                dst_dir_fd=os.open(tmp_path, os.O_RDONLY),
            )
        except fs_linux.RenameNoReplaceUnavailable:
            skip_or_fail("renameat2(RENAME_NOREPLACE) is unavailable here")
    return request.param


def replace(path, data=NEW, scratch="scratch"):
    temporary = path.parent.parent / scratch
    temporary.write_bytes(data)
    os.rename(temporary, path)


def after_verify(monkeypatch, action):
    """Run ``action`` once the pre-move verification has passed (the race window)."""
    real = intake_spool.Delivery.verify_for_ack

    def hooked(self, spool_fd):
        real(self, spool_fd)
        monkeypatch.setattr(intake_spool.Delivery, "verify_for_ack", real)
        action()

    monkeypatch.setattr(intake_spool.Delivery, "verify_for_ack", hooked)


def test_noreplace_rename_never_replaces(tmp_path):
    (tmp_path / "a").write_bytes(b"1")
    (tmp_path / "b").write_bytes(b"2")
    fd = os.open(tmp_path, os.O_RDONLY)
    try:
        fs_linux.rename_noreplace("a", "b", src_dir_fd=fd, dst_dir_fd=fd)
    except fs_linux.RenameNoReplaceUnavailable:
        skip_or_fail("renameat2(RENAME_NOREPLACE) is unavailable here")
    except FileExistsError:
        assert (tmp_path / "b").read_bytes() == b"2" and (tmp_path / "a").exists()
    else:
        pytest.fail("rename replaced an existing target")
    finally:
        os.close(fd)


def test_single_replaced_before_move_is_never_deleted(tmp_path, monkeypatch, mode):
    spool, store = make_dirs(tmp_path)
    path = put(spool, "scan.pdf")
    after_verify(monkeypatch, lambda: replace(path))
    report = ingest(spool, store)
    assert [(e.source, e.reason) for e in report.blocked] == [("scan.pdf", "ack_conflict")]
    assert report.acknowledged == () and len(report.secured) == 1
    old = report.secured[0].intake_id
    assert report.unacknowledged == (old,)
    assert path.read_bytes() == NEW and not (spool / (HIDDEN + old)).exists()
    assert not (spool / "acknowledged" / old / "scan.pdf").exists()
    again = ingest(spool, store)
    assert [e.source for e in again.acknowledged] == ["scan.pdf"] and again.unacknowledged == (old,)
    new = again.acknowledged[0].intake_id
    assert (spool / "acknowledged" / new / "scan.pdf").read_bytes() == NEW
    assert {s.state for s in list_intakes(store)} == {"secured", "acknowledged"}


def test_fallback_replacement_between_link_and_removal_is_restored(tmp_path, monkeypatch):
    spool, store = make_dirs(tmp_path)
    monkeypatch.setattr(fs_linux, "rename_noreplace", unavailable)
    path = put(spool, "scan.pdf")
    calls = []

    def fsync_then_replace(descriptor):
        fsync_directory(descriptor)
        if not calls:
            replace(path)
        calls.append(descriptor)

    monkeypatch.setattr(intake_move, "fsync_directory", fsync_then_replace)
    report = ingest(spool, store)
    # The original is safely in acknowledged/; the replacement went back to its name.
    (event,) = report.acknowledged
    assert (spool / "acknowledged" / event.intake_id / "scan.pdf").read_bytes() == PDF
    assert path.read_bytes() == NEW and not (spool / (HIDDEN + event.intake_id)).exists()
    monkeypatch.undo()
    assert len(ingest(spool, store).acknowledged) == 1 and not path.exists()


def test_fallback_newer_file_keeps_the_hidden_replacement(tmp_path, monkeypatch):
    spool, store = make_dirs(tmp_path)
    monkeypatch.setattr(fs_linux, "rename_noreplace", unavailable)
    path = put(spool, "scan.pdf")
    real_fsync = intake_move.fsync_directory
    state = []

    def replace_once(descriptor):
        real_fsync(descriptor)
        if not state:
            state.append(1)
            replace(path)

    real_settle = intake_move.settle_hidden

    def newer_first(spool_fd, name, hidden, expected):
        replace(path, b"newest", scratch="scratch2")
        real_settle(spool_fd, name, hidden, expected)

    monkeypatch.setattr(intake_move, "fsync_directory", replace_once)
    monkeypatch.setattr(intake_move, "settle_hidden", newer_first)
    report = ingest(spool, store)
    (secured,) = report.secured
    hidden = spool / (HIDDEN + secured.intake_id)
    assert [(e.source, e.reason) for e in report.blocked] == [("scan.pdf", "ack_conflict")]
    assert hidden.read_bytes() == NEW and path.read_bytes() == b"newest"
    monkeypatch.undo()
    # Recovery cannot restore it either; it stays reported, the original is acknowledged.
    again = ingest(spool, store)
    assert [e.intake_id for e in again.acknowledged][:1] == [secured.intake_id]
    assert [e.reason for e in again.blocked] == ["ack_conflict"]
    assert hidden.read_bytes() == NEW


def interrupted_fallback(tmp_path, hidden_data):
    """Fallback move crashed after link and rename to the hidden name."""
    spool, store = make_dirs(tmp_path)
    source = put(spool, "scan.pdf")
    assert run_cli(spool, store, fault="ingest-after-record").returncode == -signal.SIGKILL
    (status,) = list_intakes(store)
    target = spool / "acknowledged" / status.intake_id
    target.mkdir(parents=True)
    os.link(source, target / "scan.pdf")
    hidden = spool / (HIDDEN + status.intake_id)
    os.rename(source, hidden)
    if hidden_data is not None:
        hidden.unlink()
        hidden.write_bytes(hidden_data)
    return spool, store, status.intake_id, hidden


def test_leftover_hidden_entry_of_ours_is_removed(tmp_path):
    spool, store, intake_id, hidden = interrupted_fallback(tmp_path, None)
    report = ingest(spool, store)
    assert [e.intake_id for e in report.acknowledged] == [intake_id]
    assert report.secured == () and report.blocked == ()
    assert not hidden.exists() and not (spool / "scan.pdf").exists()
    assert (spool / "acknowledged" / intake_id / "scan.pdf").read_bytes() == PDF


def test_leftover_hidden_replacement_returns_to_its_name_and_is_secured(tmp_path):
    spool, store, intake_id, hidden = interrupted_fallback(tmp_path, NEW)
    report = ingest(spool, store)
    assert [e.intake_id for e in report.acknowledged][0] == intake_id
    assert len(report.acknowledged) == 2 and len(report.secured) == 1
    assert not hidden.exists() and not (spool / "scan.pdf").exists()
    other = report.secured[0].intake_id
    assert (spool / "acknowledged" / other / "scan.pdf").read_bytes() == NEW


def test_leftover_hidden_replacement_is_kept_when_the_name_is_taken(tmp_path):
    spool, store, intake_id, hidden = interrupted_fallback(tmp_path, NEW)
    (spool / "scan.pdf").write_bytes(b"newest")
    report = ingest(spool, store)
    assert ("scan.pdf", "ack_conflict") in [(e.source, e.reason) for e in report.blocked]
    assert hidden.read_bytes() == NEW
    assert [e.intake_id for e in report.acknowledged][0] == intake_id


def test_hidden_entries_without_a_record_are_never_touched(tmp_path):
    spool, store = make_dirs(tmp_path)
    stray = spool / (HIDDEN + "in-20260101T000000Z-" + "a" * 16)
    stray.write_bytes(b"unknown")
    other = spool / (HIDDEN + "not-an-id")
    other.write_bytes(b"unknown")
    report = ingest(spool, store)
    assert report.blocked == () and report.secured == ()
    assert stray.read_bytes() == b"unknown" and other.read_bytes() == b"unknown"


def test_batch_swapped_before_move_is_put_back(tmp_path, monkeypatch, mode):
    spool, store = make_dirs(tmp_path)
    directory = put_batch(spool, "batch", {"a.bin": b"1"})
    elsewhere = tmp_path / "elsewhere"

    def swap():
        os.rename(directory, elsewhere)
        put_batch(spool, "batch", {"b.bin": b"2"})

    after_verify(monkeypatch, swap)
    report = ingest(spool, store)
    assert [(e.source, e.reason) for e in report.blocked] == [("batch", "ack_conflict")]
    assert report.acknowledged == () and len(report.unacknowledged) == 1
    assert sorted(p.name for p in directory.iterdir()) == ["b.bin", "intake.json"]
    assert sorted(p.name for p in elsewhere.iterdir()) == ["a.bin", "intake.json"]
    old = report.secured[0].intake_id
    assert not (spool / "acknowledged" / old).exists()
    again = ingest(spool, store)
    assert [e.source for e in again.acknowledged] == ["batch"]
    new = again.acknowledged[0].intake_id
    assert (spool / "acknowledged" / new / "b.bin").read_bytes() == b"2"


def test_batch_listing_changed_before_move_is_put_back(tmp_path, monkeypatch, mode):
    spool, store = make_dirs(tmp_path)
    directory = put_batch(spool, "batch", {"a.bin": b"1"})
    after_verify(monkeypatch, lambda: (directory / "late.txt").write_bytes(b"late"))
    report = ingest(spool, store)
    assert [(e.source, e.reason) for e in report.blocked] == [("batch", "ack_conflict")]
    assert report.acknowledged == ()
    assert sorted(p.name for p in directory.iterdir()) == ["a.bin", "intake.json", "late.txt"]
    assert not (spool / "acknowledged" / report.secured[0].intake_id).exists()
    assert IntakeStore.open_existing(store).unacknowledged_ids() == (report.secured[0].intake_id,)


def test_directories_are_fsynced_before_a_recovered_ack(tmp_path, monkeypatch):
    spool, store = make_dirs(tmp_path)
    put(spool, "scan.pdf")
    assert run_cli(spool, store, fault="ingest-after-move").returncode == -signal.SIGKILL
    events = []
    real_fsync = fsync_directory
    monkeypatch.setattr(
        "iceshelf_capture.ingest.fsync_directory", lambda d: (events.append("f"), real_fsync(d))
    )
    real_ack = IntakeStore.publish_ack

    def ack(self, intake_id):
        events.append("ack")
        return real_ack(self, intake_id)

    monkeypatch.setattr(IntakeStore, "publish_ack", ack)
    assert len(ingest(spool, store).acknowledged) == 1
    assert events[:4] == ["f", "f", "f", "ack"]
