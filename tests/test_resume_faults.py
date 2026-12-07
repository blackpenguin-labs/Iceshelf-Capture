"""Kill the real CLI at every resumable journal/publication boundary."""

import json
import signal

import pytest
from resume_helpers import assert_complete, cli, setup_run

from iceshelf_capture.journal import read_journal
from iceshelf_capture.publication import sha256
from iceshelf_capture.status import run_status

CASES = []
for schema in (1, 2, 3):
    names = ["result.pdf"] if schema < 3 else ["result-1.pdf", "result-2.pdf"]
    boundaries = ["after-started", "before-complete", "after-staged-COMPLETE"]
    boundaries += [
        f"after-{step}-{name}"
        for name in names + ["plan.json", "features.json", "manifest.json"]
        for step in ("temp", "staged", "linked", "published")
    ]
    CASES.extend((schema, boundary) for boundary in boundaries)


@pytest.mark.parametrize("schema,boundary", CASES)
def test_abort_and_resume(tmp_path, schema, boundary):
    paths, plan, out, expected = setup_run(tmp_path, schema)
    originals = [p.read_bytes() for p in paths]
    aborted = cli(paths, plan, out, fault=boundary)
    assert aborted.returncode == -signal.SIGKILL, aborted.stderr
    assert not (out / "COMPLETE").exists()
    # Status and resume share one view of the directory: every crash here is resumable.
    assert run_status(out).state == "resumable"
    before = read_journal(out)
    published = {name: (out / name).read_bytes() for name in before.published}
    inodes = {name: (out / name).stat().st_ino for name in before.published}
    resumed = cli(paths, plan, out, resume=True)
    assert resumed.returncode == 0, resumed.stderr
    assert_complete(out, expected)
    assert run_status(out).state == "complete"
    state = read_journal(out)
    assert state.completed.receipt_sha256 == sha256((out / "COMPLETE").read_bytes())
    records = [json.loads(line) for line in (out / ".spcap/journal.jsonl").read_text().splitlines()]
    names = [r["name"] for r in records if r["event"] == "published"]
    assert len(names) == len(set(names)) == len(expected) + 4
    assert set(names) == set(expected) | {"plan.json", "features.json", "manifest.json", "COMPLETE"}
    for name, data in published.items():
        assert (out / name).read_bytes() == data
        assert (out / name).stat().st_ino == inodes[name]
    assert [p.read_bytes() for p in paths] == originals
    assert not list(out.glob("*.tmp"))
    # Fresh and resumed provenance/engine metadata must be identical. PDF IDs can change,
    # so compare separately from the output hashes and dependent receipt hashes.
    fresh = out.with_name("fresh")
    completed = cli(paths, plan, fresh)
    assert completed.returncode == 0, completed.stderr
    actual = assert_complete(out, expected)
    baseline = assert_complete(fresh, expected)
    if schema < 3:
        actual.pop("output_sha256")
        baseline.pop("output_sha256")
    else:
        for value in (actual, baseline):
            for output in value["outputs"]:
                output.pop("sha256")
    assert actual == baseline


@pytest.mark.parametrize("schema", [1, 2, 3])
@pytest.mark.parametrize("boundary", ["after-linked-COMPLETE", "after-published-COMPLETE"])
def test_abort_after_complete_publication_is_terminal(tmp_path, schema, boundary):
    paths, plan, out, expected = setup_run(tmp_path, schema)
    result = cli(paths, plan, out, fault=boundary)
    assert result.returncode == -signal.SIGKILL
    assert_complete(out, expected)
    assert read_journal(out).completed is None
    # COMPLETE is the success boundary even without the final journal record.
    assert run_status(out).state == "complete"
    blocked = cli(paths, plan, out, resume=True)
    assert blocked.returncode != 0
    assert "already complete" in blocked.stderr


def test_environment_alone_does_not_enable_faults(tmp_path):
    paths, plan, out, expected = setup_run(tmp_path, 1)
    result = cli(paths, plan, out, fault="after-started", authorized=False)
    assert result.returncode == 0, result.stderr
    assert_complete(out, expected)
