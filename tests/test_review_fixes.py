"""Regression tests for S1b.3 review: durability, bounded status and crash recovery."""

import json
import os
import signal
import stat
import subprocess
import sys
from dataclasses import asdict, replace

import pytest
from resume_helpers import cli, setup_run
from test_artifact_store import key
from test_status import _historical_run, _resign_manifest, publish, started
from typer.testing import CliRunner

from iceshelf_capture import journal, limits, resume, status
from iceshelf_capture.artifact_store import ArtifactStore
from iceshelf_capture.cli import app
from iceshelf_capture.core import apply_plan, create_plan
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.journal import read_journal


@pytest.mark.parametrize("schema", [2, 3, 4, 5])
def test_complete_rejects_unplanned_exclusion(tmp_path, schema):
    output = _historical_run(tmp_path, schema)
    manifest = json.loads((output / "manifest.json").read_bytes())
    if schema >= 3:
        excluded = dict(manifest["outputs"][0]["pages"][0])
        excluded = {
            key: excluded[key] for key in ("source_page_id", "input_id", "source_page_number")
        }
    else:
        excluded = {
            "source_page_id": manifest["pages"][0]["source_page_id"],
            "source_page_number": 1,
        }
    manifest["excluded"] = [{**excluded, "reason": "foreign exclusion"}]
    _resign_manifest(output, manifest)
    assert status.run_status(output).reason == "complete_invalid"


@pytest.mark.parametrize("field", ["output_id", "file_name", "page_count", "is_copy"])
def test_complete_rejects_batch_output_fields(tmp_path, field):
    output = _historical_run(tmp_path, 3)
    manifest = json.loads((output / "manifest.json").read_bytes())
    result = manifest["outputs"][0]
    if field == "is_copy":
        result["pages"][0][field] = True
    else:
        result[field] = {"output_id": "output-2", "file_name": "other.pdf", "page_count": 1}[field]
    if field == "file_name":
        (output / "result-1.pdf").rename(output / "other.pdf")
        path = output / "COMPLETE"
        receipt = json.loads(path.read_bytes())
        receipt["outputs"][0]["file_name"] = "other.pdf"
        path.write_text(json.dumps(receipt))
    _resign_manifest(output, manifest)
    assert status.run_status(output).reason == "complete_invalid"


def test_complete_fixture_stays_complete(complete):
    assert status.run_status(complete).state == "complete"


def test_publish_directory_durability(tmp_path, monkeypatch):
    started(tmp_path)
    run = resume.Run(tmp_path, read_journal(tmp_path).started, None)
    run.stage("result.pdf", b"pdf")
    events = []
    real_sync = os.fsync
    real_append = resume.append_record

    def sync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            events.append("dir")
        real_sync(fd)

    def append(directory, record):
        events.append("published")
        real_append(directory, record)

    monkeypatch.setattr(os, "fsync", sync)
    monkeypatch.setattr(resume, "append_record", append)
    run.publish("result.pdf")
    assert events == ["dir", "published", "dir", "dir"]


@pytest.mark.parametrize("schema", [1, 2, 3])
def test_unrecorded_expected_temp_is_removed(tmp_path, schema):
    paths, plan, out, expected = setup_run(tmp_path, schema)
    assert cli(paths, plan, out, fault="after-started").returncode == -signal.SIGKILL
    temp = out / (next(iter(expected)) + ".tmp")
    temp.write_bytes(b"crashed before staged")
    result = cli(paths, plan, out, resume=True)
    assert result.returncode == 0, result.stderr
    assert not temp.exists()


@pytest.mark.parametrize(
    "name,kind",
    [
        ("other.tmp", "file"),
        (".spdf-abcdefgh", "file"),
        ("result.pdf.tmp", "symlink"),
        ("result.pdf.tmp", "directory"),
    ],
)
def test_cleanup_never_removes_unowned_entries(tmp_path, name, kind):
    started(tmp_path)
    path = tmp_path / name
    if kind == "symlink":
        path.symlink_to(tmp_path / "absent")
    elif kind == "directory":
        path.mkdir()
    else:
        path.touch()
    review = journal.review_directory(tmp_path, read_journal(tmp_path), {"result.pdf"})
    assert review.unexpected == [name]
    assert not review.leftovers


@pytest.mark.parametrize("schema", [1, 3])
def test_limits_are_pinned(tmp_path, schema):
    paths, plan, out, _ = setup_run(tmp_path, schema)
    assert cli(paths, plan, out, fault="after-started").returncode == -signal.SIGKILL
    state = read_journal(out)
    for name, value in asdict(limits.DEFAULT_LIMITS).items():
        assert state.started.limits[name] == float(value)
    if schema == 3:
        assert state.started.limits["batch_inputs"] == 32.0
    path = journal.journal_path(out)
    start = json.loads(path.read_bytes().splitlines()[0])
    start["limits"]["file_size_bytes"] += 1
    path.write_text(json.dumps(start) + "\n")
    before = path.read_bytes()
    result = cli(paths, plan, out, resume=True)
    assert result.returncode != 0
    assert "identity differs" in result.stderr
    assert path.read_bytes() == before


@pytest.fixture
def complete(source, tmp_path):
    out = tmp_path / "run"
    apply_plan(create_plan(source, ((1, 90),)), source, out)
    return out


@pytest.mark.parametrize("change", ["missing", "invalid", "digest", "schema"])
def test_complete_requires_valid_bound_plan(complete, change):
    path = complete / "plan.json"
    if change == "missing":
        path.unlink()
    elif change == "invalid":
        path.write_text("{}")
    else:
        plan = json.loads(path.read_bytes())
        if change == "digest":
            plan["operations"][0]["degrees_clockwise"] = 180
        else:
            del plan["schema_version"]
        path.write_text(json.dumps(plan))
    assert status.run_status(complete).reason == "complete_invalid"


@pytest.mark.parametrize("target", ["manifest", "receipt"])
def test_schema_valid_wrong_hashes(complete, target):
    if target == "manifest":
        receipt = json.loads((complete / "COMPLETE").read_bytes())
        receipt["manifest_sha256"] = "0" * 64
        (complete / "COMPLETE").write_text(json.dumps(receipt))
    else:
        path = journal.journal_path(complete)
        lines = path.read_bytes().splitlines()
        record = json.loads(lines[-1])
        record["receipt_sha256"] = "0" * 64
        path.write_bytes(b"\n".join(lines[:-1]) + b"\n" + json.dumps(record).encode() + b"\n")
    assert status.run_status(complete).reason == "complete_invalid"


def test_complete_extra_file_and_leftover_policy(complete):
    extra = complete / "extra"
    extra.touch()
    assert status.run_status(complete).reason == "unexpected_file"
    extra.unlink()
    temp = complete / "COMPLETE.tmp"
    temp.write_bytes(b"leftover")
    assert status.run_status(complete).reason == "unexpected_file"
    path = journal.journal_path(complete)
    path.write_bytes(b"\n".join(path.read_bytes().splitlines()[:-1]) + b"\n")
    assert status.run_status(complete).state == "complete"


@pytest.mark.parametrize("schema", [2, 3])
def test_missing_names_from_plan(tmp_path, schema):
    paths, plan_path, out, expected = setup_run(tmp_path, schema)
    # Read the CLI-created plan without executing Apply.
    plan = status._plans.validate_json(plan_path.read_bytes())
    started(out, plan)
    publish(out, "plan.json", plan_path.read_bytes())
    result = status.run_status(out)
    assert result.state == "resumable"
    assert set(result.missing) == set(expected) | {"COMPLETE", "features.json", "manifest.json"}


def test_valid_json_over_real_cap(source, tmp_path):
    plan = create_plan(source, ((1, 90),))
    started(tmp_path, plan)
    data = plan.model_dump_json().encode() + b" " * (8 * 1024 * 1024)
    json.loads(data)
    publish(tmp_path, "plan.json", data)
    assert status.run_status(tmp_path).reason == "plan_invalid"


def test_pdf_hash_limit(complete, monkeypatch):
    monkeypatch.setattr(status, "DEFAULT_LIMITS", replace(limits.DEFAULT_LIMITS, file_size_bytes=1))
    assert status.run_status(complete).reason == "complete_invalid"


@pytest.mark.parametrize("name", ["lock", "artifacts/index.jsonl"])
def test_fifo_cannot_hang_status_or_writer(tmp_path, name):
    started(tmp_path)
    path = tmp_path / ".spcap" / name
    path.parent.mkdir(exist_ok=True)
    os.mkfifo(path)
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from pathlib import Path; from iceshelf_capture.status import run_status; "
            "import sys; assert run_status(Path(sys.argv[1])).state == 'blocked'",
            str(tmp_path),
        ],
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    if name == "lock":
        with pytest.raises(CaptureError, match="regular"):
            with journal.writer_lock(tmp_path):
                pytest.fail("FIFO lock accepted")
    else:
        store = ArtifactStore(tmp_path)
        digest = store.put(b"blob")
        with pytest.raises(CaptureError):
            store.append(key(), digest)


def test_direct_journal_fifo_read_is_nonblocking(tmp_path):
    started(tmp_path)
    path = journal.journal_path(tmp_path)
    path.unlink()
    os.mkfifo(path)
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from pathlib import Path; "
            "from iceshelf_capture.journal import read_journal; "
            "from iceshelf_capture.errors import CaptureError; "
            "\ntry: read_journal(Path(sys.argv[1]))"
            "\nexcept CaptureError: sys.exit(0)"
            "\nsys.exit(1)",
            str(tmp_path),
        ],
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr


def test_unreadable_directory_fixed_cli_error(tmp_path, monkeypatch):
    real = type(tmp_path).iterdir

    def unreadable(path):
        if path == tmp_path:
            raise PermissionError("PRIVATE PATH AND DETAIL")
        return real(path)

    started(tmp_path)
    monkeypatch.setattr(type(tmp_path), "iterdir", unreadable)
    assert status.run_status(tmp_path).reason == "io_error"
    result = CliRunner().invoke(app, ["status", str(tmp_path)])
    assert result.exit_code == 4
    assert "io_error" in result.stdout
    assert "PRIVATE" not in result.stdout + result.stderr
    assert str(tmp_path) not in result.stdout + result.stderr


@pytest.mark.parametrize("fault", ["short", "exception"])
def test_index_append_rolls_back(tmp_path, monkeypatch, fault):
    store = ArtifactStore(tmp_path)
    digest = store.put(b"blob")
    store.append(key(), digest)
    path = store.path / "index.jsonl"
    before = path.read_bytes()
    real_write = os.write

    def broken(fd, data):
        real_write(fd, data[:5])
        if fault == "exception":
            raise OSError("write failed")
        return 5

    monkeypatch.setattr(os, "write", broken)
    with pytest.raises((CaptureError, OSError)):
        store.append(key(), digest)
    assert path.read_bytes() == before
    assert len(store.entries()) == 1


def test_index_torn_tail_and_blob_orphans(tmp_path):
    started(tmp_path)
    store = ArtifactStore(tmp_path)
    digest = store.put(b"blob")
    store.append(key(), digest)
    path = store.path / "index.jsonl"
    with path.open("ab") as stream:
        stream.write(b'{"partial":')
    assert len(store.entries()) == 1
    store.append(key(), digest)
    assert len(store.entries()) == 2
    orphan = store.path / ".blob-crashed"
    orphan.write_bytes(b"partial")
    assert status.run_status(tmp_path).state == "resumable"
    store.put(b"new blob")
    assert not orphan.exists()


@pytest.mark.parametrize(
    "adapter,value",
    [
        (status._manifests, {"schema_version": "manifest/1"}),
        (
            status._receipts,
            {
                "plan_digest": "a" * 64,
                "manifest_sha256": "b" * 64,
                "outputs": [{"file_name": "result.pdf", "sha256": "c" * 64}],
            },
        ),
    ],
)
def test_schema_discriminator_is_required(adapter, value):
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        adapter.validate_json(json.dumps(value))


def test_manifest_schema_discriminator_required(complete):
    value = json.loads((complete / "manifest.json").read_bytes())
    del value["schema_version"]
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        status._manifests.validate_json(json.dumps(value))


def test_blob_orphan_symlink_is_not_deleted(tmp_path):
    started(tmp_path)
    store = ArtifactStore(tmp_path)
    store.put(b"blob")
    target = tmp_path / "original"
    target.write_bytes(b"keep")
    orphan = store.path / ".blob-link"
    orphan.symlink_to(target)
    store.put(b"new")
    assert orphan.is_symlink()
    assert target.read_bytes() == b"keep"
    assert status.run_status(tmp_path).state == "blocked"


def test_artifact_nonregular_entries_block(tmp_path):
    started(tmp_path)
    store = ArtifactStore(tmp_path)
    digest = store.put(b"blob")
    store.append(key(), digest)
    (store.path / digest).unlink()
    (store.path / digest).mkdir()
    assert status.run_status(tmp_path).reason == "unexpected_file"
