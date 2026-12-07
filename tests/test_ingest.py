"""Folder/spool intake (S2b): classification, snapshots, manifests, and the store contract."""

import json
import os
import stat
import time
import typing

import pytest
from intake_helpers import PDF, ingest, make_dirs, original, put, put_batch, store_files

from iceshelf_capture import intake_snapshot, intake_spool
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.ingest import ingest_once
from iceshelf_capture.intake_store import IntakeStore, exclusive_lock, list_intakes
from iceshelf_capture.models_intake import BlockedReason, IngestReport, WaitingReason
from iceshelf_capture.publication import sha256


def reasons(report: IngestReport) -> dict[str, str]:
    return {e.source: e.reason for e in (*report.waiting, *report.blocked)}


def test_single_file_secured_and_acknowledged(tmp_path):
    spool, store = make_dirs(tmp_path)
    put(spool, "scan.pdf")
    report = ingest(spool, store)
    assert [e.source for e in report.secured] == ["scan.pdf"]
    assert report.acknowledged == report.secured
    assert report.waiting == report.blocked == report.unacknowledged == ()
    intake_id = report.secured[0].intake_id
    (status,) = list_intakes(store)
    assert (status.intake_id, status.state, status.kind) == (intake_id, "acknowledged", "single")
    (item,) = status.files
    assert (item.position, item.name, item.size_bytes) == (1, "scan.pdf", len(PDF))
    assert (item.sha256, item.media_type) == (sha256(PDF), "application/pdf")
    assert original(store, PDF) == PDF
    assert stat.S_IMODE((store / "originals" / sha256(PDF)).stat().st_mode) == 0o600
    assert store_files(store, "intakes") == [f"{intake_id}.ack.json", f"{intake_id}.json"]
    assert store_files(store, "staging") == []
    assert not (spool / "scan.pdf").exists()
    assert (spool / "acknowledged" / intake_id / "scan.pdf").read_bytes() == PDF
    assert stat.S_IMODE(store.stat().st_mode) == 0o700


def test_in_progress_and_reserved_names_are_ignored(tmp_path):
    spool, store = make_dirs(tmp_path)
    names = [".hidden.pdf", "a.part", "a.partial", "b.tmp", "c.crdownload", "d~"]
    for name in names:
        (spool / name).write_bytes(PDF)
    (spool / "acknowledged").mkdir()
    (spool / "acknowledged" / "stale.pdf").write_bytes(PDF)
    assert ingest(spool, store) == IngestReport()
    assert sorted(p.name for p in spool.iterdir()) == sorted(
        [*names, "acknowledged", ".spcap-ingest.lock"]
    )
    assert (spool / "acknowledged" / "stale.pdf").exists()


def test_acknowledged_must_be_a_directory(tmp_path):
    spool, store = make_dirs(tmp_path)
    (spool / "acknowledged").write_bytes(b"not a directory")
    with pytest.raises(CaptureError, match="acknowledged"):
        ingest(spool, store)


def test_batch_waits_for_marker_then_follows_manifest_order(tmp_path):
    spool, store = make_dirs(tmp_path)
    files = {"a.pdf": PDF + b"a", "z.pdf": PDF + b"z", "m.png": b"\x89PNG\r\n\x1a\nrest"}
    directory = put_batch(spool, "batch", files, marker=False)
    assert reasons(ingest(spool, store)) == {"batch": "incomplete"}
    manifest = {
        "schema_version": "intake/1",
        "files": [
            {"name": "z.pdf"},
            {"name": "m.png"},
            {"name": "a.pdf", "size_bytes": len(files["a.pdf"])},
        ],
    }
    (directory / "intake.json").write_text(json.dumps(manifest))
    report = ingest(spool, store)
    (event,) = report.secured
    assert report.acknowledged == report.secured and not report.waiting
    (status,) = list_intakes(store)
    assert [(f.position, f.name) for f in status.files] == [
        (1, "z.pdf"),
        (2, "m.png"),
        (3, "a.pdf"),
    ]
    assert [f.media_type for f in status.files] == [
        "application/pdf",
        "image/png",
        "application/pdf",
    ]
    record = IntakeStore.open_existing(store).record(event.intake_id)
    marker = (spool / "acknowledged" / event.intake_id / "intake.json").read_bytes()
    assert record.marker_sha256 == sha256(marker) and record.kind == "batch"
    assert original(store, marker) == marker
    moved = spool / "acknowledged" / event.intake_id
    assert sorted(p.name for p in moved.iterdir()) == sorted([*files, "intake.json"])
    assert not directory.exists()


def _manifest(files: str, version: str = "intake/1") -> bytes:
    return f'{{"schema_version":"{version}","files":{files}}}'.encode()


@pytest.mark.parametrize(
    ("manifest", "reason"),
    [
        (b"not json", "invalid_manifest"),
        (b'{"schema_version":"intake/1","files":[],"x":1}', "invalid_manifest"),
        (_manifest('[{"name":"a.bin"}]', "intake/2"), "invalid_manifest"),
        (_manifest("[]"), "invalid_manifest"),
        (_manifest('[{"name":"a.bin"},{"name":"a.bin"}]'), "invalid_manifest"),
        (_manifest('[{"name":"../a.bin"}]'), "invalid_manifest"),
        (_manifest('[{"name":"x.part"}]'), "invalid_manifest"),
        (_manifest('[{"name":"intake.json"}]'), "invalid_manifest"),
        (_manifest('[{"name":"a.bin","size_bytes":"3"}]'), "invalid_manifest"),
        (_manifest('[{"name":"a.bin","size_bytes":2}]'), "manifest_mismatch"),
        (_manifest('[{"name":"a.bin","sha256":"' + "0" * 64 + '"}]'), "manifest_mismatch"),
    ],
)
def test_bad_manifest_blocks_and_leaves_batch_in_place(tmp_path, manifest, reason):
    spool, store = make_dirs(tmp_path)
    directory = put_batch(spool, "batch", {"a.bin": b"abc"}, manifest=manifest)
    report = ingest(spool, store)
    assert reasons(report) == {"batch": reason}
    assert report.blocked and not report.secured and not report.acknowledged
    assert sorted(p.name for p in directory.iterdir()) == ["a.bin", "intake.json"]
    assert store_files(store, "intakes") == [] and store_files(store, "originals") == []
    assert store_files(store, "staging") == []


def test_oversized_manifest_is_invalid(tmp_path):
    spool, store = make_dirs(tmp_path)
    padding = b" " * (intake_spool.MAX_MANIFEST_BYTES + 1)
    put_batch(spool, "batch", {"a.bin": b"abc"}, manifest=b'{"files":[]}' + padding)
    assert reasons(ingest(spool, store)) == {"batch": "invalid_manifest"}


def test_matching_size_and_hash_are_accepted(tmp_path):
    spool, store = make_dirs(tmp_path)
    manifest = {
        "schema_version": "intake/1",
        "files": [{"name": "a.bin", "size_bytes": 3, "sha256": sha256(b"abc")}],
    }
    put_batch(spool, "batch", {"a.bin": b"abc"}, manifest=manifest)
    assert len(ingest(spool, store).acknowledged) == 1


def test_batch_entry_rules(tmp_path):
    spool, store = make_dirs(tmp_path)
    one = put_batch(spool, "unexpected", {"a.bin": b"1"})
    (one / "stray.txt").write_bytes(b"?")
    two = put_batch(spool, "missing", {"a.bin": b"1", "b.bin": b"2"})
    (two / "b.bin").unlink()
    three = put_batch(spool, "progress", {"a.bin": b"1"})
    (three / "b.bin.part").write_bytes(b"?")
    four = put_batch(spool, "linked", {"a.bin": b"1"})
    (four / "a.bin").unlink()
    (four / "a.bin").symlink_to(spool / "unexpected" / "stray.txt")
    assert reasons(ingest(spool, store)) == {
        "unexpected": "unexpected_entry",
        "missing": "incomplete",
        "progress": "in_progress",
        "linked": "unsafe_entry",
    }
    assert (four / "a.bin").is_symlink() and store_files(store, "intakes") == []
    (three / "b.bin.part").unlink()
    assert [e.source for e in ingest(spool, store).acknowledged] == ["progress"]


def test_unsafe_spool_entries_are_never_followed_or_moved(tmp_path):
    spool, store = make_dirs(tmp_path)
    outside = tmp_path / "outside.pdf"
    outside.write_bytes(PDF)
    (spool / "link.pdf").symlink_to(outside)
    (spool / "dirlink").symlink_to(tmp_path)
    os.mkfifo(spool / "pipe")
    report = ingest(spool, store)
    assert reasons(report) == {
        "link.pdf": "unsafe_entry",
        "dirlink": "unsafe_entry",
        "pipe": "unsafe_entry",
    }
    assert (spool / "link.pdf").is_symlink() and (spool / "dirlink").is_symlink()
    assert outside.read_bytes() == PDF and not (spool / "acknowledged").exists()


def test_invalid_utf8_name_is_blocked(tmp_path):
    spool, store = make_dirs(tmp_path)
    bad = os.path.join(os.fsencode(spool), b"bad-\xff.pdf")
    with open(bad, "wb") as stream:
        stream.write(PDF)
    report = ingest(spool, store)
    assert [(e.source, e.reason) for e in report.blocked] == [("bad-\\udcff.pdf", "invalid_name")]
    assert os.path.exists(bad)


def test_changed_source_is_unstable_and_staging_is_cleaned(tmp_path, monkeypatch):
    spool, store = make_dirs(tmp_path)
    path = put(spool, "grow.pdf")
    real_copy = intake_snapshot.SnapshotSet.copy

    def copy_then_change(self, source):
        snapshot = real_copy(self, source)
        with path.open("ab") as stream:
            stream.write(b"more")
        return snapshot

    monkeypatch.setattr(intake_snapshot.SnapshotSet, "copy", copy_then_change)
    report = ingest(spool, store)
    assert reasons(report) == {"grow.pdf": "unstable"} and not report.secured
    assert store_files(store, "staging") == [] and store_files(store, "intakes") == []
    assert path.read_bytes() == PDF + b"more"
    monkeypatch.undo()
    assert len(ingest(spool, store).acknowledged) == 1


def test_replaced_source_during_copy_is_unstable(tmp_path, monkeypatch):
    spool, store = make_dirs(tmp_path)
    path = put(spool, "swap.pdf")
    real_copy = intake_snapshot.SnapshotSet.copy

    def copy_then_replace(self, source):
        snapshot = real_copy(self, source)
        other = tmp_path / "other.pdf"
        other.write_bytes(PDF)
        os.rename(other, path)
        return snapshot

    monkeypatch.setattr(intake_snapshot.SnapshotSet, "copy", copy_then_replace)
    assert reasons(ingest(spool, store)) == {"swap.pdf": "unstable"}
    assert store_files(store, "staging") == []


def test_vanished_source_is_waiting(tmp_path, monkeypatch):
    spool, store = make_dirs(tmp_path)
    path = put(spool, "gone.pdf")
    real_copy = intake_snapshot.SnapshotSet.copy

    def copy_then_remove(self, source):
        snapshot = real_copy(self, source)
        path.unlink()
        return snapshot

    monkeypatch.setattr(intake_snapshot.SnapshotSet, "copy", copy_then_remove)
    assert reasons(ingest(spool, store)) == {"gone.pdf": "vanished"}
    assert store_files(store, "staging") == []


def test_min_age_settling_is_only_a_waiting_hint(tmp_path, monkeypatch):
    spool, store = make_dirs(tmp_path)
    put(spool, "fresh.pdf")
    assert reasons(ingest(spool, store, min_age=3600.0)) == {"fresh.pdf": "settling"}
    assert (spool / "fresh.pdf").exists() and store_files(store, "intakes") == []
    from types import SimpleNamespace

    from iceshelf_capture import ingest as ingest_module

    # Age both mtime and ctime: utime alone updates ctime to the present.
    now = time.time_ns() + 10_000_000_000
    monkeypatch.setattr(ingest_module, "time", SimpleNamespace(time_ns=lambda: now))
    assert len(ingest(spool, store, min_age=0.2).acknowledged) == 1


@pytest.mark.parametrize("value", [-1.0, float("nan"), float("inf")])
def test_min_age_must_be_a_finite_non_negative_number(tmp_path, value):
    spool, store = make_dirs(tmp_path)
    with pytest.raises(CaptureError, match="minimum age"):
        ingest(spool, store, min_age=value)


def test_second_round_is_a_no_op(tmp_path):
    spool, store = make_dirs(tmp_path)
    put(spool, "a.pdf")
    put_batch(spool, "batch", {"x.bin": b"1"})
    (spool / "link").symlink_to(spool / "a.pdf")
    first = ingest(spool, store)
    assert len(first.acknowledged) == 2
    before = list_intakes(store)
    second = ingest(spool, store)
    assert (second.secured, second.acknowledged) == ((), ())
    assert second.blocked == first.blocked and list_intakes(store) == before


def test_same_bytes_delivered_again_share_one_original(tmp_path):
    spool, store = make_dirs(tmp_path)
    put(spool, "first.pdf")
    first = ingest(spool, store)
    put(spool, "first.pdf")
    put(spool, "second.pdf")
    second = ingest(spool, store)
    assert len(second.acknowledged) == 2
    ids = {first.secured[0].intake_id, *(e.intake_id for e in second.secured)}
    assert len(ids) == 3 and len(list_intakes(store)) == 3
    assert store_files(store, "originals") == [sha256(PDF)]
    for intake_id in ids:
        assert (spool / "acknowledged" / intake_id).is_dir()


@pytest.mark.parametrize(
    ("data", "media_type"),
    [
        (b"\x00" * 100 + b"x", "application/octet-stream"),
        (b"II*\x00rest", "image/tiff"),
        (b"MM\x00*rest", "image/tiff"),
        (b"\xff\xd8\xff\xe0rest", "image/jpeg"),
        (b"\x89PNG\r\n\x1a\nrest", "image/png"),
        (b"junk" * 100 + b"%PDF-1.7\n", "application/pdf"),
        (b"junk" * 300 + b"%PDF-1.7\n", "application/octet-stream"),
        (b"", "application/octet-stream"),
    ],
)
def test_media_type_comes_from_magic_bytes_only(tmp_path, data, media_type):
    spool, store = make_dirs(tmp_path)
    put(spool, "document.pdf", data)
    ingest(spool, store)
    (status,) = list_intakes(store)
    assert status.files[0].media_type == media_type
    assert original(store, data) == data


def test_limits_block_without_moving(tmp_path, monkeypatch):
    spool, store = make_dirs(tmp_path)
    monkeypatch.setattr(intake_spool, "MAX_FILE_BYTES", 10)
    monkeypatch.setattr(intake_spool, "MAX_BATCH_BYTES", 5)
    monkeypatch.setattr(intake_spool, "MAX_BATCH_FILES", 2)
    put(spool, "big.pdf", b"x" * 11)
    put(spool, "ok.pdf", b"x" * 10)
    put_batch(spool, "bytes", {"a": b"123", "b": b"456"})
    put_batch(spool, "count", {"a": b"1", "b": b"2", "c": b"3"})
    report = ingest(spool, store)
    assert reasons(report) == {"big.pdf": "too_large", "bytes": "too_large", "count": "too_large"}
    assert [e.source for e in report.acknowledged] == ["ok.pdf"]
    assert (spool / "big.pdf").exists() and (spool / "bytes" / "a").exists()
    assert store_files(store, "staging") == []


def test_ack_conflict_when_source_changes_before_move(tmp_path, monkeypatch):
    spool, store = make_dirs(tmp_path)
    path = put(spool, "late.pdf")
    real = intake_spool.Delivery.verify_for_ack

    def touch_then_verify(self, spool_fd):
        with path.open("ab") as stream:
            stream.write(b"!")
        real(self, spool_fd)

    monkeypatch.setattr(intake_spool.Delivery, "verify_for_ack", touch_then_verify)
    report = ingest(spool, store)
    assert reasons(report) == {"late.pdf": "ack_conflict"}
    assert len(report.secured) == 1 and not report.acknowledged
    assert report.unacknowledged == (report.secured[0].intake_id,)
    assert path.exists()
    (status,) = list_intakes(store)
    assert status.state == "secured"
    monkeypatch.undo()
    # The changed file is a new delivery; the old record stays reported as unacknowledged.
    again = ingest(spool, store)
    assert len(again.acknowledged) == 1 and len(again.unacknowledged) == 1


def test_batch_ack_conflict_when_target_exists(tmp_path, monkeypatch):
    spool, store = make_dirs(tmp_path)
    put_batch(spool, "batch", {"a.bin": b"1"})
    monkeypatch.setattr(
        "iceshelf_capture.intake_store.new_intake_id", lambda: "in-20260101T000000Z-" + "a" * 16
    )
    (spool / "acknowledged" / ("in-20260101T000000Z-" + "a" * 16)).mkdir(parents=True)
    report = ingest(spool, store)
    assert reasons(report) == {"batch": "ack_conflict"} and (spool / "batch").is_dir()


def test_leftover_staging_files_are_removed(tmp_path):
    spool, store = make_dirs(tmp_path)
    ingest(spool, store)
    (store / "staging" / ("a" * 32 + ".tmp")).write_bytes(b"partial")
    (store / "staging" / "keep.txt").write_bytes(b"not ours")
    ingest(spool, store)
    assert store_files(store, "staging") == ["keep.txt"]


def test_lock_contention_fails_fast(tmp_path):
    spool, store = make_dirs(tmp_path)
    with IntakeStore.create(store).lock(), pytest.raises(CaptureError, match="this store"):
        ingest(spool, store)
    other = tmp_path / "other-store"
    with (
        exclusive_lock(spool / ".spcap-ingest.lock", "held"),
        pytest.raises(CaptureError, match="this spool"),
    ):
        ingest(spool, other)
    assert ingest(spool, store) == IngestReport()


def test_store_and_spool_must_be_separate(tmp_path):
    spool, _ = make_dirs(tmp_path)
    for store in (spool, spool / "store", tmp_path):
        with pytest.raises(CaptureError, match="not contain each other"):
            ingest(spool, store)
    with pytest.raises(CaptureError, match="existing directory"):
        ingest(tmp_path / "missing", tmp_path / "store")
    assert not (spool / "store").exists()


def test_corrupt_original_is_never_reused(tmp_path):
    spool, store = make_dirs(tmp_path)
    put(spool, "a.pdf")
    ingest(spool, store)
    (store / "originals" / sha256(PDF)).write_bytes(b"corrupt")
    put(spool, "b.pdf")
    with pytest.raises(CaptureError, match="does not match its hash"):
        ingest(spool, store)
    assert (spool / "b.pdf").exists()


def test_all_reasons_are_fixed_codes():
    assert set(typing.get_args(WaitingReason)) == {
        "incomplete",
        "in_progress",
        "settling",
        "unstable",
        "vanished",
    }
    assert "unsafe_entry" in typing.get_args(BlockedReason)


def test_public_api_is_exported():
    from iceshelf_capture import core

    assert core.ingest_once is ingest_once and callable(core.watch)
    assert core.list_intakes is list_intakes
