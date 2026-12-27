"""Crash, lost lease, and I/O failure across the consumer boundary end in one publication (#188).

The reference consumer is the harness. Each case stops a job at one named boundary, then
starts it again twice. Whatever happened, the end is the same: the original is unchanged,
every source page is accounted for, the store holds exactly the receipt's document, and one
acknowledgement names it. Boundaries inside Apply are covered one by one in
``test_resume_faults``; this module proves that they compose with the host's own steps.
"""

import errno
import fcntl
import json
import os
import re
import select
import shutil
import signal
import subprocess
import sys
from pathlib import Path

import pytest
from recovery_helpers import contents, snapshot

from examples import neutral_consumer
from iceshelf_capture import journal, limits
from iceshelf_capture.diagnostics import error_report
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.publication import sha256
from iceshelf_capture.status import run_status

LAUNCHER = Path(__file__).with_name("consumer_launcher.py")
ACCOUNTING = {"source_pages": 3, "output_occurrences": 3, "explicit_copies": 1, "excluded": 1}

# (owner of the transition, boundary, how the next start brings the run to its receipt)
BOUNDARIES = [
    ("host", "plan-stored", "applied"),
    ("capture", "after-started", "resumed"),
    ("capture", "after-published-result-1.pdf", "resumed"),
    ("capture", "before-complete", "resumed"),
    ("capture", "after-published-COMPLETE", "kept"),
    ("host", "document-written", "kept"),
    ("host", "document-stored", "kept"),
    ("host", "acknowledged", "kept"),
]


def launch(source, workdir, *, owner=None, boundary=None):
    """One start of the consumer in its own process, optionally ended at ``boundary``."""
    env = dict(os.environ)
    env.pop("ICESHELF_CAPTURE_FAULT_POINT", None)
    env.pop("HOST_FAULT_POINT", None)
    env.pop("HOST_PAUSE_BEFORE_STARTED", None)
    if boundary:
        env["HOST_FAULT_POINT" if owner == "host" else "ICESHELF_CAPTURE_FAULT_POINT"] = boundary
    command = [sys.executable, str(LAUNCHER), str(source), str(workdir)]
    command += ["--isolation", limits.DEFAULT_MODE]
    return subprocess.run(command, env=env, capture_output=True, text=True, timeout=120)


def published(workdir: Path) -> tuple[list[str], list[dict]]:
    """Names in the host's store and the acknowledgements, as they are on disk."""
    store, acknowledged = workdir / "store", workdir / "acknowledged"
    names = sorted(path.name for path in store.iterdir()) if store.exists() else []
    records = (
        [json.loads(path.read_bytes()) for path in sorted(acknowledged.iterdir())]
        if acknowledged.exists()
        else []
    )
    return names, records


def assert_published_once(source, workdir, original, report):
    """The end state every case must reach, read from disk and not from a report alone."""
    (document,) = report["documents"]
    names, records = published(workdir)
    assert names == [f"{document}.pdf"]
    assert sha256((workdir / "store" / names[0]).read_bytes()) == document
    assert [record["documents"] for record in records] == [[document]]
    assert records[0]["source_sha256"] == original == sha256(source.read_bytes())
    assert report["accounting"] == ACCOUNTING and report["original_unchanged"] is True
    assert run_status(workdir / "job" / "run").state == "complete"


@pytest.mark.parametrize(
    "owner,boundary,processing", BOUNDARIES, ids=[f"{row[0]}:{row[1]}" for row in BOUNDARIES]
)
def test_a_process_death_at_a_boundary_ends_in_exactly_one_publication(
    source, tmp_path, owner, boundary, processing
):
    workdir = tmp_path / "host"
    workdir.mkdir()
    original = sha256(source.read_bytes())

    killed = launch(source, workdir, owner=owner, boundary=boundary)
    assert killed.returncode == -signal.SIGKILL, killed.stderr
    assert killed.stdout == ""  # a killed job reported no success
    names, records = published(workdir)
    assert records == [] or boundary == "acknowledged"
    if not (workdir / "job" / "run" / "COMPLETE").exists():
        # No receipt, so nothing of this job reached the host's store.
        assert names == []
    assert sha256(source.read_bytes()) == original

    first = launch(source, workdir)
    assert first.returncode == 0, first.stdout + first.stderr
    report = json.loads(first.stdout)
    assert report["processing"] == processing
    assert report["acknowledgement"] == ("kept" if boundary == "acknowledged" else "recorded")
    assert_published_once(source, workdir, original, report)

    second = launch(source, workdir)
    assert second.returncode == 0, second.stdout + second.stderr
    again = json.loads(second.stdout)
    assert (again["processing"], again["acknowledgement"]) == ("kept", "kept")
    assert again["documents"] == report["documents"]
    assert_published_once(source, workdir, original, again)


def interrupted(source, workdir):
    workdir.mkdir()
    killed = launch(source, workdir, owner="capture", boundary="after-published-result-1.pdf")
    assert killed.returncode == -signal.SIGKILL, killed.stderr
    assert run_status(workdir / "job" / "run").state == "resumable"


def test_a_second_worker_does_not_take_over_a_run_that_is_still_held(source, tmp_path):
    """A lost lease: the first holder may still write, so the newcomer stops and publishes
    nothing. When the holder is gone the same start finishes the job."""
    workdir = tmp_path / "host"
    interrupted(source, workdir)
    original = sha256(source.read_bytes())
    run = workdir / "job" / "run"
    with journal.writer_lock(run):
        refused = launch(source, workdir)
        assert refused.returncode == 1
        assert json.loads(refused.stdout) == {
            "outcome": "failed",
            "stage": "process",
            "code": "RUN_BUSY",
            "action": "recover",
            "context": {},
        }
        assert published(workdir) == ([], [])
        assert run_status(run).state == "resumable"
    finished = launch(source, workdir)
    assert finished.returncode == 0, finished.stdout + finished.stderr
    report = json.loads(finished.stdout)
    assert report["processing"] == "resumed"
    assert_published_once(source, workdir, original, report)


def fd_path(descriptor: int) -> str:
    return os.readlink(f"/proc/self/fd/{descriptor}")


def break_io(monkeypatch, operation, pattern, number):
    """Make the real ``os`` call fail for the matching file, as a full, read-only, or
    forbidden disk would. ``write`` first writes half of the data, so a partial file stays."""
    real = getattr(os, operation)

    def broken(*args, **kwargs):
        target = str(args[1]) if operation == "link" else fd_path(args[0])
        if re.search(pattern, target):
            if operation == "write":
                real(args[0], args[1][: len(args[1]) // 2])
            raise OSError(number, "synthetic")
        return real(*args, **kwargs)

    monkeypatch.setattr(os, operation, broken)


def start(source, workdir, stages=None):
    workdir.mkdir(exist_ok=True)  # the host's own directory; a start does not create it
    return neutral_consumer.run(source, workdir, isolation=limits.DEFAULT_MODE, stages=stages)


SHA = "[0-9a-f]{64}"

# (failing os call, file it fails for, errno, stage of the consumer, run state afterwards)
IO_FAILURES = {
    "disk-full-while-staging": (
        ("fsync", r"/job/run/result-1\.pdf\.tmp$", errno.ENOSPC),
        ("process", "resumable"),
    ),
    "read-only-while-publishing-an-output": (
        ("link", r"/job/run/result-1\.pdf$", errno.EROFS),
        ("process", "resumable"),
    ),
    "disk-full-while-storing": (
        ("write", rf"/store/\.{SHA}\.tmp$", errno.ENOSPC),
        ("publish", "complete"),
    ),
    "permission-denied-while-storing": (
        ("link", rf"/store/{SHA}\.pdf$", errno.EACCES),
        ("publish", "complete"),
    ),
    "read-only-acknowledgement": (
        ("link", rf"/acknowledged/{SHA}\.json$", errno.EROFS),
        ("publish", "complete"),
    ),
}


@pytest.mark.parametrize("case", IO_FAILURES)
def test_an_io_failure_names_its_stage_and_the_next_start_recovers(
    source, tmp_path, monkeypatch, capsys, case
):
    """The failure is raised by the operation itself: an fsync, a link, or a write that stops
    halfway. What it leaves behind is what the next start has to cope with."""
    (operation, pattern, number), (stage, state) = IO_FAILURES[case]
    workdir = tmp_path / "host"
    workdir.mkdir()
    original = sha256(source.read_bytes())
    arguments = [str(source), str(workdir), "--isolation", limits.DEFAULT_MODE]
    with monkeypatch.context() as patch:
        break_io(patch, operation, pattern, number)
        assert neutral_consumer.main(arguments) == 1
    output = capsys.readouterr()
    assert json.loads(output.out) == {
        "outcome": "failed",
        "stage": stage,
        "code": "IO_ERROR",
        "action": "operator",
        "context": {"errno": errno.errorcode[number]},
    }
    assert str(workdir) not in output.out + output.err
    assert sha256(source.read_bytes()) == original
    run = workdir / "job" / "run"
    assert run_status(run).state == state
    names, records = published(workdir)
    assert records == []  # nothing was acknowledged
    if case == "disk-full-while-staging":
        assert (run / "result-1.pdf.tmp").exists() and not (run / "result-1.pdf").exists()
    if case == "disk-full-while-storing":
        (partial,) = (workdir / "store").iterdir()  # half a document under the private name
        assert partial.name.startswith(".") and 0 < partial.stat().st_size

    report = start(source, workdir)
    assert report["processing"] == ("resumed" if state == "resumable" else "kept")
    assert report["acknowledgement"] == "recorded"
    assert_published_once(source, workdir, original, report)  # includes: no leftover file


def test_two_starts_never_work_on_one_job_at_the_same_time(source, tmp_path):
    """The host's own lease. Without it two publishers could write the same private file."""
    workdir = tmp_path / "host"
    workdir.mkdir()
    killed = launch(source, workdir, owner="capture", boundary="after-published-COMPLETE")
    assert killed.returncode == -signal.SIGKILL, killed.stderr
    original = sha256(source.read_bytes())
    descriptor = os.open(workdir, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        refused = launch(source, workdir)
        assert refused.returncode == 1
        assert json.loads(refused.stdout) == {
            "outcome": "stopped",
            "stage": "lease",
            "reason": "another worker holds this job",
        }
        assert published(workdir) == ([], [])
    finally:
        os.close(descriptor)
    finished = launch(source, workdir)
    assert finished.returncode == 0, finished.stdout + finished.stderr
    assert_published_once(source, workdir, original, json.loads(finished.stdout))


def test_stored_documents_block_a_new_run_when_the_run_directory_is_lost(source, tmp_path, capsys):
    """Publication died before its acknowledgement, and the run directory did not survive.
    A new Apply would usually store a second document with other bytes, so the job stops."""
    workdir = tmp_path / "host"
    workdir.mkdir()
    killed = launch(source, workdir, owner="host", boundary="document-stored")
    assert killed.returncode == -signal.SIGKILL, killed.stderr
    (document,) = [path for path in (workdir / "store").iterdir() if path.suffix == ".pdf"]
    shutil.rmtree(workdir / "job" / "run")
    arguments = [str(source), str(workdir), "--isolation", limits.DEFAULT_MODE]
    assert neutral_consumer.main(arguments) == 1
    assert json.loads(capsys.readouterr().out) == {
        "outcome": "stopped",
        "stage": "lease",
        "reason": "a job with published documents has no run directory",
    }
    assert published(workdir) == ([document.name], [])
    assert not (workdir / "job" / "run").exists()


@pytest.mark.parametrize("window", ["after-the-link", "before-the-link", "plan-after-the-link"])
def test_a_crash_inside_an_exclusive_json_write_leaves_no_second_record(source, tmp_path, window):
    """``write_new_json`` links a private ``.spdf-*`` file to the final name and removes it.
    A process that dies in between leaves that file; the next start must not count it."""
    workdir = tmp_path / "host"
    workdir.mkdir()
    original = sha256(source.read_bytes())
    first = start(source, workdir)
    (record,) = (workdir / "acknowledged").iterdir()
    plan = workdir / "job" / "plan.json"
    if window == "after-the-link":
        (record.parent / ".spdf-ab12cd_3").write_bytes(record.read_bytes())
    elif window == "before-the-link":
        record.rename(record.parent / ".spdf-ab12cd_3")
    else:
        (plan.parent / ".spdf-ab12cd_3").write_bytes(plan.read_bytes())
    again = start(source, workdir)
    assert again["acknowledgement"] == ("recorded" if window == "before-the-link" else "kept")
    assert again["documents"] == first["documents"]
    assert_published_once(source, workdir, original, again)  # exactly one record on disk
    assert sorted(path.name for path in plan.parent.iterdir()) == ["plan.json", "run"]


def test_cleanup_removes_exactly_this_hosts_unfinished_files(source, tmp_path):
    """The private file of a document and the temporary file of an exclusive JSON write go;
    plan, document, record, and everything inside Capture's run directory stay."""
    workdir = tmp_path / "host"
    first = start(source, workdir)
    inside_run = workdir / "job" / "run" / "result-1.pdf.tmp.note"
    inside_run.write_bytes(b"not the host's directory")
    before = contents(workdir)
    unfinished = [
        workdir / "store" / f".{first['documents'][0]}.tmp",
        workdir / "job" / ".spdf-ab12cd_3",
        workdir / "acknowledged" / ".spdf-ab12cd_3",
    ]
    for path in unfinished:
        path.write_bytes(b"x")
    neutral_consumer.sweep(workdir)
    assert contents(workdir) == before and inside_run.exists()


def test_a_run_directory_reserved_before_its_first_record_stops_for_the_operator(source, tmp_path):
    """A journal-less directory is busy while its writer lives, blocked after it dies (#196)."""
    workdir = tmp_path / "host"
    workdir.mkdir()
    original = sha256(source.read_bytes())
    job, run = workdir / "job", workdir / "job" / "run"
    with subprocess.Popen(
        [sys.executable, LAUNCHER, source, workdir, "--isolation", limits.DEFAULT_MODE],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={**os.environ, "HOST_PAUSE_BEFORE_STARTED": "1"},
    ) as writer:
        try:
            assert select.select([writer.stdout], [], [], 30)[0], "Writer did not reserve the run"
            assert writer.stdout.readline() == b"before-started\n"
            plan = neutral_consumer.read_plan(job)
            assert sorted(str(path.relative_to(run)) for path in run.rglob("*")) == [
                ".spcap",
                ".spcap/lock",
            ]
            assert (run / ".spcap" / "lock").stat().st_size == 0
            before = snapshot(workdir)
            state = run_status(run)
            assert (state.state, state.reason) == ("resumable", "writer_active")
            for _ in range(2):
                denied = launch(source, workdir)
                assert denied.returncode == 1
                assert json.loads(denied.stdout) == {
                    "outcome": "stopped",
                    "stage": "lease",
                    "reason": "another worker holds this job",
                }
            for resume, error_type, code in (
                (False, FileExistsError, "OUTPUT_EXISTS"),
                (True, CaptureError, "RUN_BLOCKED"),
            ):
                with pytest.raises(error_type) as error:
                    neutral_consumer.apply_batch_plan(
                        plan, [source], run, isolation=limits.DEFAULT_MODE, resume=resume
                    )
                assert error_report(error.value).code == code
            assert snapshot(workdir) == before
        finally:
            writer.kill()
            writer.communicate(timeout=10)
        assert writer.returncode == -signal.SIGKILL

    for _ in range(2):
        denied = launch(source, workdir)
        assert denied.returncode == 1
        assert json.loads(denied.stdout) == {
            "outcome": "stopped",
            "stage": "process",
            "reason": "run is blocked: journal_missing",
        }
        assert published(workdir) == ([], []) and snapshot(workdir) == before

    # The host has stopped the writer and now owns the job lease. Preserve the evidence
    # outside the host's fixed job layout before allocating the same run name again.
    preserved = tmp_path / "quarantined-run"
    evidence = snapshot(run)
    with neutral_consumer.job_lock(workdir):
        run.rename(preserved)
    for expected in ("applied", "kept"):
        attempt = launch(source, workdir)
        assert attempt.returncode == 0, attempt.stdout + attempt.stderr
        report = json.loads(attempt.stdout)
        assert report["processing"] == expected and report["plan_digest"] == plan.plan_digest
        assert_published_once(source, workdir, original, report)
        assert snapshot(preserved) == evidence
