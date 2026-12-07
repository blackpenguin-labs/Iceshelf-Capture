"""Resume compares published metadata before any recovery mutation (#7 audit follow-up)."""

import json
import signal

import pytest
from resume_helpers import cli, setup_run, snapshot
from test_textlayer import layer_run  # noqa: F401  (module fixture)

from iceshelf_capture.errors import CaptureError
from iceshelf_capture.publication import canonical_json, sha256
from iceshelf_capture.textlayer_execution import apply_textlayer_plan

pytestmark = pytest.mark.tessdata


def identities(out):
    return {str(p.relative_to(out)): (p.lstat().st_dev, p.lstat().st_ino) for p in out.rglob("*")}


def tamper_published_manifest(out):
    """Change published manifest bytes and their journal hashes, then tear the tail."""
    manifest = out / "manifest.json"
    data = canonical_json({**json.loads(manifest.read_bytes()), "engine_versions": {}}) + b"\n"
    manifest.write_bytes(data)
    journal = out / ".spcap" / "journal.jsonl"
    records = [json.loads(line) for line in journal.read_bytes().split(b"\n") if line]
    for record in records:
        if record.get("name") == "manifest.json":
            record["sha256"] = sha256(data)
            if record["event"] == "staged":
                record["size_bytes"] = len(data)
    journal.write_bytes(
        b"".join(canonical_json(record) + b"\n" for record in records) + b'{"event":'
    )
    (out / "COMPLETE.tmp").write_bytes(b"leftover")


@pytest.mark.parametrize("schema", [1, 2, 3])
def test_apply_rejects_differing_metadata_before_cleanup(tmp_path, schema):
    paths, plan, out, _ = setup_run(tmp_path, schema)
    stopped = cli(paths, plan, out, fault="after-published-manifest.json")
    assert stopped.returncode == -signal.SIGKILL, stopped.stderr
    tamper_published_manifest(out)
    before, identity = snapshot(out), identities(out)
    result = cli(paths, plan, out, resume=True)
    assert result.returncode != 0 and "metadata differs" in result.stderr, result.stderr
    assert not (out / "COMPLETE").exists()
    assert snapshot(out) == before
    assert identities(out) == identity


def test_textlayer_rejects_differing_metadata_before_cleanup(layer_run, tmp_path, monkeypatch):  # noqa: F811
    _, _, run, observation, plan, _, _ = layer_run
    from iceshelf_capture.resume import Run

    target = tmp_path / "interrupted"
    original = Run.json

    def stop_before_complete(self, name, value):
        if name == "COMPLETE":
            raise CaptureError("test interruption")
        original(self, name, value)

    with monkeypatch.context() as patch:
        patch.setattr(Run, "json", stop_before_complete)
        with pytest.raises(CaptureError, match="test interruption"):
            apply_textlayer_plan(plan, run, [observation], target)
    tamper_published_manifest(target)
    before, identity = snapshot(target), identities(target)
    with pytest.raises(CaptureError, match="metadata differs"):
        apply_textlayer_plan(plan, run, [observation], target, resume=True)
    assert not (target / "COMPLETE").exists()
    assert snapshot(target) == before
    assert identities(target) == identity
