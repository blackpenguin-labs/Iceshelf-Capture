import json

import pytest
from batch_helpers import make_input, make_plan
from typer.testing import CliRunner

from iceshelf_capture.artifact_store import ArtifactKey, ArtifactStore
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.cli import app
from iceshelf_capture.core import apply_plan, create_plan
from iceshelf_capture.journal import Completed, Published, Staged, Started, append_record
from iceshelf_capture.publication import sha256
from iceshelf_capture.status import run_status


def started(output, plan=None):
    (output / ".spcap").mkdir(parents=True)
    append_record(
        output,
        Started(
            plan_schema=plan.schema_version if plan else "plan/1",
            plan_digest=plan.plan_digest if plan else "a" * 64,
            input_sha256=("b" * 64,),
            engine_versions={},
            isolation="limits-only",
            limits={},
            artifacts=_artifacts(plan),
        ),
    )


def _artifacts(plan):
    outputs = (
        tuple(o.file_name for o in plan.outputs)
        if plan is not None and plan.schema_version == "plan/3"
        else ("result.pdf",)
    )
    return (*outputs, "plan.json", "features.json", "manifest.json", "COMPLETE")


def publish(output, name, data):
    (output / name).write_bytes(data)
    append_record(output, Staged(name=name, sha256=sha256(data), size_bytes=len(data)))
    append_record(output, Published(name=name, sha256=sha256(data)))


def snapshot(output):
    return {
        str(p.relative_to(output)): (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
        for p in output.rglob("*")
    }


def test_complete_single(source, tmp_path):
    output = tmp_path / "run"
    apply_plan(create_plan(source, ((1, 90),)), source, output)
    before = snapshot(output)
    assert run_status(output).state == "complete"
    assert snapshot(output) == before
    result = CliRunner().invoke(app, ["status", str(output), "--json"])
    assert result.exit_code == 0
    assert json.loads(result.stdout)["schema_version"] == "status/1"
    (output / "result.pdf").write_bytes(b"changed")
    assert run_status(output).reason == "complete_invalid"


def test_complete_batch(tmp_path):
    source = make_input(tmp_path / "source.pdf", "status")
    plan = make_plan([source], [[(1, 1, 0, False)], [(1, 2, 0, False)]])
    output = tmp_path / "run"
    apply_batch_plan(plan, [source], output)
    assert run_status(output).state == "complete"
    (output / "result-2.pdf").unlink()
    assert run_status(output).reason == "complete_invalid"


def test_resumable_with_known_and_unknown_outputs(source, tmp_path):
    output = tmp_path / "run"
    plan = create_plan(source, ((1, 90),))
    started(output, plan)
    assert run_status(output).missing is None
    publish(output, "plan.json", plan.model_dump_json().encode())
    append_record(output, Staged(name="result.pdf", sha256=sha256(b"staged"), size_bytes=6))
    (output / "result.pdf.tmp").write_bytes(b"staged")
    before = snapshot(output)
    result = run_status(output)
    assert result.state == "resumable"
    assert result.published == ("plan.json",)
    assert result.staged_only == ("result.pdf",)
    assert result.missing == ("COMPLETE", "features.json", "manifest.json", "result.pdf")
    assert snapshot(output) == before
    cli = CliRunner().invoke(app, ["status", str(output), "--json"])
    assert cli.exit_code == 3
    assert json.loads(cli.stdout)["missing"] == list(result.missing)
    human = CliRunner().invoke(app, ["status", str(output)])
    assert human.exit_code == 3
    assert len(human.stdout.splitlines()) == 1


@pytest.mark.parametrize(
    "reason",
    [
        "journal_missing",
        "journal_invalid",
        "hash_mismatch",
        "unexpected_file",
        "complete_invalid",
        "plan_invalid",
        "artifact_index_invalid",
        "not_a_run_directory",
    ],
)
def test_blocked_reasons(tmp_path, reason):
    output = tmp_path / "run"
    if reason == "not_a_run_directory":
        pass
    elif reason == "journal_missing":
        output.mkdir()
    else:
        started(output)
        if reason == "journal_invalid":
            (output / ".spcap/journal.jsonl").write_bytes(b"invalid\n")
        elif reason == "hash_mismatch":
            publish(output, "result.pdf", b"valid")
            (output / "result.pdf").write_bytes(b"changed")
        elif reason == "unexpected_file":
            (output / "extra").write_bytes(b"extra")
        elif reason == "complete_invalid":
            (output / "COMPLETE").write_bytes(b"{}")
        elif reason == "plan_invalid":
            publish(output, "plan.json", b"{}")
        else:
            store = ArtifactStore(output)
            store.put(b"blob")
            (store.path / "index.jsonl").write_bytes(b"invalid\n")
    before = snapshot(output)
    assert run_status(output).reason == reason
    assert snapshot(output) == before
    cli = CliRunner().invoke(app, ["status", str(output), "--json"])
    assert cli.exit_code == 4
    assert json.loads(cli.stdout)["reason"] == reason


def test_artifact_missing_visible(tmp_path):
    output = tmp_path / "run"
    started(output)
    store = ArtifactStore(output)
    digest = store.put(b"observation")
    store.append(
        ArtifactKey(
            input_sha256="b" * 64,
            page_number=1,
            operation="ocr",
            engine_version="test",
            params_digest="c" * 64,
        ),
        digest,
    )
    (store.path / digest).unlink()
    result = run_status(output)
    assert result.state == "resumable"
    assert result.artifact_index_entries == 1
    assert result.artifact_missing_count == 1
    assert result.artifact_missing == (digest,)


def test_complete_requires_journal_completion(source, tmp_path):
    output = tmp_path / "run"
    plan = create_plan(source, ((1, 90),))
    apply_plan(plan, source, output)
    # Works both with pre-journal Apply and with the concurrent integration.
    if (output / ".spcap").exists():
        journal = output / ".spcap/journal.jsonl"
        lines = journal.read_bytes().splitlines(keepends=True)
        journal.write_bytes(b"".join(line for line in lines if b'"event":"complete"' not in line))
    else:
        started(output, plan)
    assert run_status(output).state == "complete"
    append_record(output, Completed(receipt_sha256=sha256((output / "COMPLETE").read_bytes())))
    assert run_status(output).state == "complete"


def _resign_manifest(output, manifest):
    """Rebind all hash evidence so rejection proves a provenance disagreement."""
    data = json.dumps(manifest).encode()
    (output / "manifest.json").write_bytes(data)
    receipt = json.loads((output / "COMPLETE").read_bytes())
    receipt["manifest_sha256"] = sha256(data)
    receipt_data = json.dumps(receipt).encode()
    (output / "COMPLETE").write_bytes(receipt_data)
    path = output / ".spcap/journal.jsonl"
    if not path.exists():
        return
    hashes = {"manifest.json": sha256(data), "COMPLETE": sha256(receipt_data)}
    records = [json.loads(line) for line in path.read_bytes().splitlines()]
    for record in records:
        if record.get("name") in hashes:
            record["sha256"] = hashes[record["name"]]
            if record["event"] == "staged":
                record["size_bytes"] = (output / record["name"]).stat().st_size
        if record["event"] == "complete":
            record["receipt_sha256"] = hashes["COMPLETE"]
    path.write_text("".join(json.dumps(record) + "\n" for record in records))


def _foreign_source(output, *, source_only=False):
    manifest = json.loads((output / "manifest.json").read_bytes())
    manifest["source"]["sha256"] = "0" * 64
    if not source_only:
        manifest["pages"] = []
    _resign_manifest(output, manifest)


@pytest.mark.parametrize("source_only", [False, True])
def test_complete_rejects_foreign_manifest_source(source, tmp_path, source_only):
    output = tmp_path / "run"
    apply_plan(create_plan(source, ((1, 90),)), source, output)
    assert run_status(output).state == "complete"
    _foreign_source(output, source_only=source_only)
    result = run_status(output)
    assert result.state == "blocked"
    assert result.reason == "complete_invalid"


def test_prejournal_complete_rejects_foreign_manifest_source(source, tmp_path):
    output = tmp_path / "run"
    apply_plan(create_plan(source, ((1, 90),)), source, output)
    # Historical artifacts have neither journal nor feature report.
    import shutil

    shutil.rmtree(output / ".spcap")
    (output / "features.json").unlink()
    assert run_status(output).state == "complete"
    _foreign_source(output)
    result = run_status(output)
    assert result.state == "blocked"
    assert result.reason == "complete_invalid"


def test_complete_rejects_batch_provenance_disagreement(tmp_path):
    source = make_input(tmp_path / "source.pdf", "status")
    plan = make_plan([source], [[(1, 1, 0, False), (1, 2, 90, False)]])
    output = tmp_path / "run"
    apply_batch_plan(plan, [source], output)
    assert run_status(output).state == "complete"
    manifest = json.loads((output / "manifest.json").read_bytes())
    pages = manifest["outputs"][0]["pages"]
    pages[0]["source_page_id"], pages[1]["source_page_id"] = (
        pages[1]["source_page_id"],
        pages[0]["source_page_id"],
    )
    _resign_manifest(output, manifest)
    assert run_status(output).reason == "complete_invalid"


def test_complete_rejects_manifest_schema_pairing(source, tmp_path):
    output = tmp_path / "run"
    apply_plan(create_plan(source, ((1, 90),)), source, output)
    manifest = json.loads((output / "manifest.json").read_bytes())
    manifest.update(schema_version="manifest/2", excluded=[])
    _resign_manifest(output, manifest)
    assert run_status(output).reason == "complete_invalid"


def _historical_run(tmp_path, schema):
    """Verified synthetic artifacts with only their historical schema's fields."""
    import shutil

    from deskew_fixtures import center_block, tiny_page

    from iceshelf_capture.batch_planning import digest_batch_plan
    from iceshelf_capture.status import _plans

    output = tmp_path / "historical"
    source = tmp_path / "synthetic.pdf"
    if schema >= 4:
        source.write_bytes(tiny_page(lambda image: center_block(image, size=20)))
        plan = make_plan([source], [[(1, 1, 90, False), (1, 1, 0, True)]])
        data = plan.model_dump(mode="json")
        data["schema_version"] = f"plan/{schema}"
        for index, page in enumerate(data["outputs"][0]["pages"]):
            page["deskew_degrees"] = 1.0 if index == 0 else 0.0
            if schema == 5:
                page["deskew_scale"] = 0.99 if index == 0 else 1.0
        draft = _plans.validate_json(json.dumps(data))
        data["plan_digest"] = digest_batch_plan(draft)
        plan = _plans.validate_json(json.dumps(data))
        apply_batch_plan(plan, [source], output)
    else:
        make_input(source, "historical")
        if schema == 3:
            plan = make_plan([source], [[(1, 1, 90, False), (1, 2, 0, False)]])
            apply_batch_plan(plan, [source], output)
        else:
            kwargs = {"order": (1, 2)} if schema == 2 else {}
            apply_plan(create_plan(source, ((1, 90),), **kwargs), source, output)
    shutil.rmtree(output / ".spcap")
    (output / "features.json").unlink()
    return output


@pytest.mark.parametrize("schema", [1, 2, 3, 4, 5])
def test_complete_historical_schema_pair(tmp_path, schema):
    output = _historical_run(tmp_path, schema)
    assert run_status(output).state == "complete"


@pytest.mark.parametrize("schema", [1, 2, 3, 4, 5])
@pytest.mark.parametrize("field", ["occurrence_id", "output_page_number", "delta_clockwise"])
def test_complete_rejects_plan_fixed_page_fields(tmp_path, schema, field):
    output = _historical_run(tmp_path, schema)
    manifest = json.loads((output / "manifest.json").read_bytes())
    pages = manifest["outputs"][0]["pages"] if schema >= 3 else manifest["pages"]
    pages[0][field] = pages[1][field]
    _resign_manifest(output, manifest)
    assert run_status(output).reason == "complete_invalid"


@pytest.mark.parametrize("schema", [4, 5])
@pytest.mark.parametrize("change", ["missing", "unexpected", "angle", "scale"])
def test_complete_rejects_deskew_disagreement(tmp_path, schema, change):
    if schema == 4 and change == "scale":
        pytest.skip("manifest/4 does not carry scale")
    output = _historical_run(tmp_path, schema)
    manifest = json.loads((output / "manifest.json").read_bytes())
    pages = manifest["outputs"][0]["pages"]
    if change == "missing":
        pages[0]["deskew"] = None
    elif change == "unexpected":
        pages[1]["deskew"] = pages[0]["deskew"]
    elif change == "angle":
        pages[0]["deskew"]["degrees"] = -1.0
    else:
        pages[0]["deskew"]["scale"] = 1.0
    _resign_manifest(output, manifest)
    assert run_status(output).reason == "complete_invalid"


def test_cli_error(tmp_path, monkeypatch):
    def fail(_):
        raise OSError("Cannot read directory")

    monkeypatch.setattr("iceshelf_capture.cli_status.run_status", fail)
    result = CliRunner().invoke(app, ["status", str(tmp_path)])
    assert result.exit_code == 4
    assert "io_error" in result.stdout
    assert "Cannot read directory" not in result.stdout + result.stderr
