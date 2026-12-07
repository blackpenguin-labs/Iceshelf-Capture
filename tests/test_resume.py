"""Read-only blocked resume preflight and fresh-worker reuse verification."""

import json
import signal
import subprocess
import sys

import pikepdf
import pytest
from batch_helpers import make_input
from resume_helpers import cli, setup_run, snapshot

from iceshelf_capture.journal import writer_lock
from iceshelf_capture.planning import create_plan
from iceshelf_capture.publication import sha256


@pytest.fixture(params=[1, 2, 3])
def interrupted(tmp_path, request):
    paths, plan, out, expected = setup_run(tmp_path, request.param)
    name = next(iter(expected))
    result = cli(paths, plan, out, fault="after-published-" + name)
    assert result.returncode == -signal.SIGKILL, result.stderr
    return paths, plan, out, name


def blocked(run, *, paths=None, mode=None, message=None):
    inputs, plan, out, _ = run
    before = snapshot(out)
    result = cli(inputs if paths is None else paths, plan, out, resume=True, mode=mode)
    assert result.returncode != 0
    if message:
        assert message in result.stderr
    assert snapshot(out) == before


def test_changed_input(interrupted):
    paths, _, _, _ = interrupted
    paths[0].write_bytes(paths[0].read_bytes() + b"\n%changed\n")
    blocked(interrupted)


def test_reordered_inputs(tmp_path):
    paths, plan, out, expected = setup_run(tmp_path, 3)
    assert cli(paths, plan, out, fault="after-started").returncode == -signal.SIGKILL
    blocked((paths, plan, out, next(iter(expected))), paths=paths[::-1])


def test_edited_plan(interrupted):
    _, plan, _, _ = interrupted
    value = json.loads(plan.read_bytes())
    value["plan_digest"] = "0" * 64
    plan.write_text(json.dumps(value))
    blocked(interrupted)


def test_valid_different_plan(tmp_path):
    paths, plan, out, expected = setup_run(tmp_path, 1)
    assert cli(paths, plan, out, fault="after-started").returncode == -signal.SIGKILL
    plan.write_text(create_plan(paths[0], ((1, 180),)).model_dump_json())
    blocked((paths, plan, out, next(iter(expected))), message="identity differs")


def test_different_isolation(interrupted):
    _, _, out, _ = interrupted
    journal = out / ".spcap/journal.jsonl"
    lines = journal.read_text().splitlines()
    start = json.loads(lines[0])
    start["isolation"] = "strict" if start["isolation"] == "limits-only" else "limits-only"
    lines[0] = json.dumps(start)
    journal.write_text("\n".join(lines) + "\n")
    blocked(interrupted, message="identity differs")


def test_plan_schema_differs(interrupted):
    _, _, out, _ = interrupted
    journal = out / ".spcap/journal.jsonl"
    lines = journal.read_text().splitlines()
    start = json.loads(lines[0])
    start["plan_schema"] = "plan/2" if start["plan_schema"] != "plan/2" else "plan/1"
    lines[0] = json.dumps(start)
    journal.write_text("\n".join(lines) + "\n")
    blocked(interrupted, message="identity differs")


def test_engine_versions_differ(interrupted):
    _, _, out, _ = interrupted
    journal = out / ".spcap/journal.jsonl"
    lines = journal.read_text().splitlines()
    start = json.loads(lines[0])
    start["engine_versions"]["qpdf"] = "different-version"
    lines[0] = json.dumps(start)
    journal.write_text("\n".join(lines) + "\n")
    blocked(interrupted, message="identity differs")


def test_tampered_published_file(interrupted):
    _, _, out, name = interrupted
    (out / name).write_bytes((out / name).read_bytes() + b"tampered")
    blocked(interrupted, message="missing or changed")


def test_missing_published_file(interrupted):
    _, _, out, name = interrupted
    (out / name).unlink()
    blocked(interrupted, message="missing or changed")


def test_unexpected_extra_file(interrupted):
    _, _, out, _ = interrupted
    (out / "extra.txt").write_text("unexpected")
    blocked(interrupted, message="unexpected file")


def test_existing_complete(interrupted):
    _, _, out, _ = interrupted
    (out / "COMPLETE").write_text("not even valid JSON")
    blocked(interrupted, message="already complete")


def test_missing_journal(interrupted):
    _, _, out, _ = interrupted
    (out / ".spcap/journal.jsonl").unlink()
    blocked(interrupted, message="journal is missing")


def test_corrupt_journal(interrupted):
    _, _, out, _ = interrupted
    with (out / ".spcap/journal.jsonl").open("ab") as stream:
        stream.write(b'{"bad":true}\n')
    blocked(interrupted, message="journal is invalid")


def test_torn_journal(interrupted):
    _, _, out, _ = interrupted
    with (out / ".spcap/journal.jsonl").open("ab") as stream:
        stream.write(b'{"event":')
    paths, plan, out, _ = interrupted
    result = cli(paths, plan, out, resume=True)
    assert result.returncode == 0, result.stderr
    from iceshelf_capture.journal import read_journal

    assert read_journal(out).completed is not None
    assert (out / ".spcap/journal.jsonl").read_bytes().endswith(b"\n")


def test_torn_tail_is_not_repaired_when_read_only_checks_fail(interrupted):
    _, _, out, _ = interrupted
    with (out / ".spcap/journal.jsonl").open("ab") as stream:
        stream.write(b'{"partial":')
    (out / "unexpected").touch()
    blocked(interrupted, message="unexpected file")


def test_completed_journal_without_receipt(interrupted):
    _, _, out, _ = interrupted
    with (out / ".spcap/journal.jsonl").open("a") as stream:
        stream.write(
            json.dumps(
                {"schema_version": "journal/1", "event": "complete", "receipt_sha256": "0" * 64}
            )
            + "\n"
        )
    blocked(interrupted, message="already complete")


def test_second_writer_fails_fast(interrupted):
    _, _, out, _ = interrupted
    with writer_lock(out):
        blocked(interrupted, message="Another process")


def test_reuse_checks_content_in_fresh_worker(interrupted):
    paths, _, out, name = interrupted
    # Match the page count and rotations exactly, but substitute every page's content.
    # Consistent journal hashes alone must never authorize reuse.
    with pikepdf.open(out / name) as pdf:
        rotations = [int(page.obj.get("/Rotate", 0)) for page in pdf.pages]
    decoy = make_input(paths[0].parent / "decoy.pdf", "WRONG", count=len(rotations))
    with pikepdf.open(decoy) as pdf:
        for page, rotation in zip(pdf.pages, rotations, strict=True):
            page.obj.Rotate = rotation
        pdf.save(paths[0].parent / "substitute.pdf")
    data = (paths[0].parent / "substitute.pdf").read_bytes()
    (out / name).write_bytes(data)
    journal = out / ".spcap/journal.jsonl"
    records = [json.loads(line) for line in journal.read_text().splitlines()]
    for record in records:
        if record.get("name") == name:
            record["sha256"] = sha256(data)
            if record["event"] == "staged":
                record["size_bytes"] = len(data)
    journal.write_text("".join(json.dumps(r) + "\n" for r in records))
    blocked(interrupted, message="OUTPUT_INVALID")


def test_without_resume_existing_run_is_untouched(interrupted):
    paths, plan, out, _ = interrupted
    before = snapshot(out)
    result = cli(paths, plan, out)
    assert result.returncode != 0
    assert snapshot(out) == before


def test_non_apply_json_temp_is_unexpected(interrupted):
    paths, plan, out, _ = interrupted
    leftover = out / ".spdf-interrupted-json"
    leftover.write_text("incomplete temporary JSON")
    blocked(interrupted, message="unexpected file")
    assert leftover.exists()


def test_single_writer_held_during_inventory(interrupted):
    paths, plan, out, _ = interrupted
    # Independent process owns the flock, not an in-process mock.
    script = (
        "import sys; from pathlib import Path; "
        "from iceshelf_capture.journal import writer_lock; "
        "lock=writer_lock(Path(sys.argv[1])); lock.__enter__(); "
        "print('locked', flush=True); sys.stdin.read()"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", script, str(out)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout.readline().strip() == "locked"
        result = cli(paths, plan, out, resume=True)
        assert result.returncode != 0
        assert "Another process" in result.stderr
    finally:
        process.communicate(timeout=10)
