"""Synthetic storage lifecycles, including the actual intake, Apply and cache writers."""

import errno
import json
import os
import shutil

from intake_helpers import ingest, make_dirs, put, put_batch
from test_recovery_matrix import assert_published_once, start
from typer.testing import CliRunner

from iceshelf_capture import storage_walk
from iceshelf_capture.artifact_store import ArtifactKey, ArtifactStore
from iceshelf_capture.cli import app
from iceshelf_capture.core import apply_plan, create_plan
from iceshelf_capture.intake_snapshot import identity_of
from iceshelf_capture.intake_store import list_intakes
from iceshelf_capture.journal import writer_lock
from iceshelf_capture.models_promote import PromoteReceipt
from iceshelf_capture.publication import sha256
from iceshelf_capture.status import run_status
from iceshelf_capture.storage_inventory import storage_inventory

NS = 1_000_000_000
NOW = 2_000_000_000 * NS
PRIVATE = "synthetic-private-name"
CONTENT = b"synthetic document text invisible to an inventory"


def _metadata(paths):
    observed = {}
    for path in paths:
        info = path.lstat()
        observed[path] = (
            info.st_dev,
            info.st_ino,
            info.st_mode,
            info.st_size,
            info.st_atime_ns,
            info.st_mtime_ns,
            info.st_ctime_ns,
        )
    return observed


def _bytes(paths):
    return sum(path.stat().st_size for path in paths)


def _cache(workspace):
    store = ArtifactStore(workspace)
    workspace.mkdir(exist_ok=True)
    with writer_lock(workspace):
        digest = store.put(CONTENT)
        store.append(
            ArtifactKey(
                input_sha256="c" * 64,
                page_number=1,
                operation="recognize-ocr/1",
                engine_version="synthetic",
                params_digest="d" * 64,
            ),
            digest,
        )
    return store.path / digest, store.path / "index.jsonl"


def _quarantine(root):
    identifier = "pr-20261119T132022Z-0000000000000001"
    quarantine, receipts = root / "quarantine", root / "receipts"
    quarantine.mkdir(parents=True)
    receipts.mkdir()
    payload = quarantine / f"{identifier}-{PRIVATE}"
    payload.write_bytes(CONTENT)
    terminal = receipts / f"{identifier}.quarantined.json"
    terminal.write_text(
        PromoteReceipt(
            id=identifier,
            state="quarantined",
            reason="unobserved_close",
            identity=identity_of(payload.stat()),
            size_bytes=len(CONTENT),
            staging_name=PRIVATE,
            staging_name_hex=PRIVATE.encode().hex(),
            location="quarantine/" + payload.name,
        ).model_dump_json()
    )
    return payload, terminal


def test_counts_age_privacy_and_stat_preservation_for_real_layouts(tmp_path, source):
    spool, store = make_dirs(tmp_path)
    put(spool, PRIVATE, CONTENT)
    batch = put_batch(spool, "batch", {PRIVATE: CONTENT, "other": b"yy"})
    marker_bytes = (batch / "intake.json").stat().st_size
    ingest(spool, store)
    put(spool, "waiting", b"wait")
    pending = put_batch(spool, "another-batch", {"one": b"p"})
    pending_bytes = (pending / "intake.json").stat().st_size + 1 + 4
    state = tmp_path / "state"
    payload, terminal = _quarantine(state)
    run = tmp_path / PRIVATE
    apply_plan(create_plan(source, ((1, 90),)), source, run)
    assert run_status(run).state == "complete"
    blob, index = _cache(run)  # A recognition workspace can share a run's .spcap.
    expected_run = [
        run / name
        for name in (
            "result.pdf",
            "plan.json",
            "manifest.json",
            "features.json",
            ".spcap/journal.jsonl",
        )
    ]
    metadata = list((store / "intakes").iterdir())
    original_paths = list((store / "originals").iterdir())
    for path, offset in zip(original_paths, (0, 7 * NS - 1, 15 * NS), strict=True):
        os.utime(path, ns=(1000, NOW - offset))
    expected = {
        "intake_originals": (3, len(CONTENT) + 2 + marker_bytes),
        "intake_records": (4, _bytes(metadata)),
        "intake_staging": (0, 0),
        "spool_pending": (3, pending_bytes),
        "spool_acknowledged": (4, 2 * len(CONTENT) + 2 + marker_bytes),
        "quarantine": (1, payload.stat().st_size),
        "promotion_receipts": (1, terminal.stat().st_size),
        "run_artifacts": (5, _bytes(expected_run)),
        "run_receipts": (1, (run / "COMPLETE").stat().st_size),
        "recognition_cache": (2, _bytes((blob, index))),
    }
    paths = tuple(tmp_path.rglob("*"))
    before = _metadata(paths)
    report = storage_inventory(
        intake_store=store,
        spool_dir=spool,
        promotion_states=[state],
        runs=[run],
        recognition_stores=[run],
        now_ns=NOW,
    )
    assert _metadata(paths) == before
    assert set(tmp_path.rglob("*")) == set(paths)
    assert not report["partial"]
    assert report["schema_version"] == "storage-inventory/1"
    for key, (files, size) in expected.items():
        row = report["classes"][key]
        assert (row["coverage"], row["files"], row["bytes"]) == ("observed", files, size), key
        assert (row["blocked_files"], row["eligible_files"], row["eligible_bytes"]) == (files, 0, 0)
        assert "retention_policy_unset" in row["blocked_reasons"]
    originals = report["classes"]["intake_originals"]
    assert (originals["youngest_age_seconds"], originals["oldest_age_seconds"]) == (0, 15)
    assert report["classes"]["host_publication"]["coverage"] == "external"
    assert report["classes"]["host_publication"]["bytes"] is None
    assert all(row["available_bytes"] >= 0 for row in report["capacity"])
    encoded = json.dumps(report)
    for secret in (
        str(tmp_path),
        PRIVATE,
        CONTENT.decode(),
        blob.name,
        list_intakes(store)[0].intake_id,
    ):
        assert secret not in encoded


def test_missing_pending_and_corrupt_evidence_stays_blocked(tmp_path):
    spool, store = make_dirs(tmp_path)
    put(spool, PRIVATE, CONTENT)
    ingest(spool, store)
    (record,) = list_intakes(store)
    ack = store / "intakes" / f"{record.intake_id}.ack.json"
    ack.unlink()
    (store / "intakes" / ".spdf-crash").write_bytes(b"{")
    orphan = store / "originals" / ("a" * 64)
    orphan.write_bytes(b"unreferenced")
    (store / "staging" / ("b" * 32 + ".tmp")).write_bytes(b"unfinished")
    (spool / "incomplete").mkdir()
    unknown = spool / "acknowledged" / "in-20261119T132022Z-0000000000000000"
    unknown.mkdir()
    (unknown / PRIVATE).write_bytes(CONTENT)
    state = tmp_path / "state"
    payload, terminal = _quarantine(state)
    terminal.write_bytes(b"{}")
    run = tmp_path / "run"
    (run / ".spcap").mkdir(parents=True)
    (run / ".spcap" / "journal.jsonl").write_bytes(b"torn")
    (run / "result.pdf.tmp").write_bytes(b"unfinished")
    report = storage_inventory(
        intake_store=store, spool_dir=spool, promotion_states=[state], runs=[run]
    )
    rows = report["classes"]
    assert report["partial"]
    assert "record_not_observed" in rows["intake_originals"]["blocked_reasons"]
    assert {"producer_ack_not_observed", "unfinished_write"} <= set(
        rows["intake_records"]["blocked_reasons"]
    )
    assert rows["intake_staging"]["blocked_files"] == 1
    assert rows["spool_acknowledged"]["files"] == 1
    assert rows["spool_acknowledged"]["observation_gaps"] == {"record_not_observed": 1}
    assert rows["spool_pending"]["observation_gaps"] == {"batch_manifest_missing": 1}
    assert rows["promotion_receipts"]["observation_gaps"] == {"invalid_metadata": 1}
    assert rows["quarantine"]["bytes"] == payload.stat().st_size
    assert "quarantine_receipt_not_observed" in rows["quarantine"]["blocked_reasons"]
    assert rows["run_receipts"]["files"] == 0
    assert "completion_not_observed" in rows["run_artifacts"]["blocked_reasons"]
    assert "unfinished_write" in rows["run_artifacts"]["blocked_reasons"]
    (run / "COMPLETE").write_text("{}")
    invalid = storage_inventory(runs=[run])["classes"]
    assert invalid["run_receipts"]["observation_gaps"] == {"invalid_metadata": 1}
    (run / "COMPLETE").write_text(
        json.dumps(
            {
                "schema_version": "completion/1",
                "plan_digest": "a" * 64,
                "manifest_sha256": "b" * 64,
                "output_sha256": "c" * 64,
            }
        )
    )
    incomplete = storage_inventory(runs=[run])["classes"]
    assert incomplete["run_receipts"]["observation_gaps"] == {"receipt_member_not_observed": 1}
    assert all(row["eligible_files"] == 0 for row in incomplete.values())


def test_aliases_and_foreign_directories_are_excluded(tmp_path):
    spool, store = make_dirs(tmp_path)
    put(spool, PRIVATE, CONTENT)
    ingest(spool, store)
    (record,) = list_intakes(store)
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    private_file = foreign / PRIVATE
    private_file.write_bytes(CONTENT)
    unknown = store / "originals" / "other"
    unknown.mkdir()
    (unknown / PRIVATE).write_bytes(CONTENT)
    (store / "originals" / ("c" * 64)).symlink_to(private_file)
    os.link(private_file, store / "originals" / ("d" * 64))
    os.mkfifo(store / "originals" / ("e" * 64))
    moved = spool / "acknowledged" / record.intake_id
    (moved / "unknown directory").symlink_to(foreign, target_is_directory=True)
    alias = tmp_path / "alias"
    alias.symlink_to(store, target_is_directory=True)
    before = _metadata([private_file, foreign])
    report = storage_inventory(intake_store=store, spool_dir=spool, runs=[alias / "intakes"])
    assert _metadata([private_file, foreign]) == before
    rows = report["classes"]
    assert rows["run_artifacts"]["coverage"] == "unavailable"
    assert rows["intake_originals"]["bytes"] == len(CONTENT)
    assert rows["intake_originals"]["observation_gaps"] == {
        "unsafe_entry": 2,
        "multiple_links": 1,
        "unrecognized_entry": 1,
    }
    assert rows["spool_acknowledged"]["observation_gaps"] == {"unrecognized_entry": 1}
    assert PRIVATE not in json.dumps(report)


def test_busy_writer_and_absent_host_lease_never_release_files(tmp_path):
    cache = tmp_path / "cache"
    blob, index = _cache(cache)
    with writer_lock(cache):
        row = storage_inventory(recognition_stores=[cache])["classes"]["recognition_cache"]
        assert "active_writer" in row["blocked_reasons"]
        assert row["bytes"] == _bytes((blob, index))
        assert row["eligible_files"] == 0
    report = storage_inventory(recognition_stores=[cache])
    assert "active_writer" not in report["classes"]["recognition_cache"]["blocked_reasons"]
    assert report["classes"]["recognition_cache"]["eligible_bytes"] == 0
    assert "host_lease_unverified" in report["classes"]["host_publication"]["blocked_reasons"]


def test_concurrent_ack_and_disappearance_are_partial(tmp_path, monkeypatch):
    spool, store = make_dirs(tmp_path)
    put(spool, PRIVATE, CONTENT)
    ingest(spool, store)
    (record,) = list_intakes(store)
    ack = store / "intakes" / f"{record.intake_id}.ack.json"
    held = ack.rename(tmp_path / "held")
    original = next((store / "originals").iterdir())
    member = storage_walk.Scan.file

    def concurrent(scan, directory, name, section):
        if name == f"{record.intake_id}.json":
            held.rename(ack)  # Independent producer publishes after the directory listing.
        if name == original.name:
            original.unlink()  # Independent filesystem change after readdir and before stat.
        return member(scan, directory, name, section)

    monkeypatch.setattr(storage_walk.Scan, "file", concurrent)
    report = storage_inventory(intake_store=store, spool_dir=spool)
    rows = report["classes"]
    assert report["partial"]
    assert rows["intake_records"]["observation_gaps"] == {"directory_changed": 1}
    assert "producer_ack_not_observed" in rows["intake_records"]["blocked_reasons"]
    assert rows["intake_originals"]["observation_gaps"]["entry_changed"] == 1
    assert rows["intake_originals"]["files"] == 0
    assert rows["spool_acknowledged"]["eligible_files"] == 0


def test_inaccessible_partial_missing_and_omitted_are_distinct(tmp_path, monkeypatch):
    spool, store = make_dirs(tmp_path)
    put(spool, PRIVATE, CONTENT)
    ingest(spool, store)
    restricted = (store / "originals").stat().st_ino
    open_readonly = storage_walk._readonly

    def denied(name, parent, flags):
        if os.fstat(parent).st_ino == restricted:
            raise PermissionError(errno.EACCES, "synthetic denied")
        return open_readonly(name, parent, flags)

    monkeypatch.setattr(storage_walk, "_readonly", denied)
    report = storage_inventory(intake_store=store, runs=[tmp_path / PRIVATE])
    assert report["partial"]
    rows = report["classes"]
    assert rows["intake_originals"]["coverage"] == "unavailable"
    assert rows["intake_originals"]["files"] is None
    assert rows["intake_originals"]["observation_gaps"]["permission_denied"] == 1
    assert rows["intake_records"]["coverage"] == "observed"
    assert rows["run_artifacts"]["observation_gaps"] == {"root_missing": 1}
    assert rows["run_artifacts"]["bytes"] is None
    assert rows["recognition_cache"]["coverage"] == "not_requested"
    assert report["capacity"][-1]["available_bytes"] is None
    assert PRIVATE not in json.dumps(report)


def test_bounds_duplicates_future_time_and_abandoned_cache(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    blob, index = _cache(cache)
    (blob.parent / ".blob-abandoned").write_bytes(b"temporary")
    os.utime(blob, ns=(NOW + 1, NOW + 1))
    row = storage_inventory(recognition_stores=[cache, cache], now_ns=NOW)["classes"][
        "recognition_cache"
    ]
    assert row["files"] == 3
    assert row["observation_gaps"] == {"duplicate_root": 1, "future_mtime": 1}
    assert "unfinished_write" in row["blocked_reasons"]
    assert row["eligible_files"] == 0
    limited = storage_inventory(recognition_stores=[cache], max_entries=1, now_ns=NOW)
    assert limited["partial"]
    assert limited["classes"]["recognition_cache"]["files"] == 1
    assert limited["classes"]["recognition_cache"]["observation_gaps"]["entry_limit"] == 1
    run = tmp_path / "run"
    run.mkdir()
    (run / "COMPLETE").write_bytes(b"123")
    monkeypatch.setattr(storage_walk, "METADATA_LIMIT", 3)
    limited = storage_inventory(runs=[run])
    assert limited["classes"]["run_receipts"]["observation_gaps"] == {"metadata_limit": 1}


def test_cli_coverage_and_repeatable_explicit_roots(tmp_path):
    run = CliRunner()
    first = tmp_path / "one"
    second = tmp_path / "two"
    _cache(first)
    _cache(second)
    ok = run.invoke(
        app,
        [
            "storage-inventory",
            "--recognition-store",
            str(first),
            "--recognition-store",
            str(second),
        ],
    )
    assert ok.exit_code == 0, ok.output
    report = json.loads(ok.stdout)
    assert report["classes"]["recognition_cache"]["files"] == 4
    failed = run.invoke(app, ["storage-inventory", "--recognition-store", str(tmp_path / PRIVATE)])
    assert failed.exit_code == 3
    assert PRIVATE not in failed.output
    assert not (tmp_path / PRIVATE).exists()
    assert json.loads(failed.stdout)["classes"]["recognition_cache"]["coverage"] == "unavailable"
    assert run.invoke(app, ["storage-inventory"]).exit_code == 1
    assert run.invoke(app, ["storage-inventory", "--max-entries", "0"]).exit_code == 2


def test_whole_retained_job_restores_once_after_inventory(tmp_path, source):
    site = tmp_path / "site"
    host = site / "host"
    host.mkdir(parents=True)
    original = shutil.copy2(source, site / "original.pdf")
    first = start(original, host)
    report = storage_inventory(runs=[host / "job/run"])
    assert not report["partial"]
    assert all(row["eligible_bytes"] == 0 for row in report["classes"].values())
    restored = shutil.copytree(site, tmp_path / "restored")
    original, host = restored / "original.pdf", restored / "host"
    again = start(original, host)
    assert (again["processing"], again["acknowledgement"]) == ("kept", "kept")
    assert first["documents"] == again["documents"]
    assert_published_once(original, host, sha256(source.read_bytes()), again)


def test_nested_mount_is_excluded_even_on_the_same_device(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    blob, _ = _cache(cache)
    original_mount = storage_walk._mount
    mounted_inode = blob.parent.stat().st_ino

    def mount(fd):
        ident = original_mount(fd)
        return ident + 1 if os.fstat(fd).st_ino == mounted_inode else ident

    monkeypatch.setattr(storage_walk, "_mount", mount)
    row = storage_inventory(recognition_stores=[cache])["classes"]["recognition_cache"]
    assert row["coverage"] == "unavailable"
    assert row["files"] is None and row["bytes"] is None
    assert row["observation_gaps"] == {"mount_boundary": 1}


def test_age_floor_and_reserved_run_without_a_journal(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    with writer_lock(run):
        row = storage_inventory(runs=[run])["classes"]["run_artifacts"]
    assert row["observation_gaps"] == {"run_identity_unverified": 1}
    assert row["eligible_files"] == 0 and "active_writer" in row["blocked_reasons"]
    cache = tmp_path / "cache"
    index = cache / ".spcap" / "artifacts" / "index.jsonl"
    index.parent.mkdir(parents=True)
    index.touch()
    for elapsed, age in ((NS - 1, 0), (NS, 1), (NS + 1, 1)):
        os.utime(index, ns=(0, NOW - elapsed))
        row = storage_inventory(recognition_stores=[cache], now_ns=NOW)["classes"][
            "recognition_cache"
        ]
        assert (row["youngest_age_seconds"], row["oldest_age_seconds"]) == (age, age)
