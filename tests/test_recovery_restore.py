"""Restore of a coordinated backup, and resume across a package upgrade (#188).

A backup of one finished job is the original, the host's plan, the run directory with its
journal and receipt, the stored document, and the acknowledgement. Restored complete into
an empty directory it continues without a second publication. Restored with one component
missing or damaged it either recovers that component from verified state or stops without
changing anything. An interrupted run is finished only by the installation that started it.
"""

import json
import shutil
import signal
from pathlib import Path

import pytest
from batch_helpers import make_input
from recovery_helpers import contents, snapshot
from test_recovery_matrix import assert_published_once, launch, published, start

from examples import neutral_consumer
from examples.make_sample import make_sample
from iceshelf_capture import limits, resume
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.publication import sha256
from iceshelf_capture.status import run_status

RUN = Path("host/job/run")


@pytest.fixture(scope="module")
def backup(tmp_path_factory):
    """One finished job with its original: everything a coordinated backup has to contain."""
    root = tmp_path_factory.mktemp("site")
    source = root / "source.pdf"
    make_sample(source)
    (root / "host").mkdir()
    report = start(source, root / "host")
    assert report["acknowledgement"] == "recorded"
    return root, report


@pytest.fixture
def restored(backup, tmp_path):
    """The backup copied into an empty directory at another path."""
    root, report = backup
    target = tmp_path / "restored"
    shutil.copytree(root, target)
    assert contents(target) == contents(root)
    return target, report


def outcome(root: Path, capsys) -> tuple[int, dict]:
    arguments = [str(root / "source.pdf"), str(root / "host")]
    status = neutral_consumer.main([*arguments, "--isolation", limits.DEFAULT_MODE])
    return status, json.loads(capsys.readouterr().out)


def test_a_complete_backup_continues_without_a_second_publication(restored, capsys):
    root, report = restored
    before = snapshot(root)
    status, again = outcome(root, capsys)
    assert status == 0
    assert (again["processing"], again["acknowledgement"]) == ("kept", "kept")
    assert (
        again["documents"] == report["documents"] and again["plan_digest"] == report["plan_digest"]
    )
    assert snapshot(root) == before
    original = sha256((root / "source.pdf").read_bytes())
    assert_published_once(root / "source.pdf", root / "host", original, again)


def document(root: Path) -> Path:
    (path,) = (root / "host" / "store").iterdir()
    return path


def acknowledgement(root: Path) -> Path:
    (path,) = (root / "host" / "acknowledged").iterdir()
    return path


def flip(path: Path) -> None:
    data = bytearray(path.read_bytes())
    data[len(data) // 2] ^= 0xFF
    path.write_bytes(bytes(data))


def truncate(path: Path) -> None:
    data = path.read_bytes()
    path.write_bytes(data[: len(data) // 2])


def another_run(root: Path) -> None:
    """Replace the run by a second, equally valid run of the same plan with other output.

    Output bytes depend on the second in which a run writes them (the PDF document ID), so
    the run is repeated until its document differs from the stored one.
    """
    plan = neutral_consumer.read_plan(root / "host" / "job")
    stored = document(root).stem
    fresh = root / "fresh-run"
    for _ in range(8):
        apply_batch_plan(plan, [root / "source.pdf"], fresh, isolation=limits.DEFAULT_MODE)
        if sha256((fresh / "result-1.pdf").read_bytes()) != stored:
            break
        shutil.rmtree(fresh)
    else:
        raise AssertionError("eight runs in a row wrote identical output bytes")
    shutil.rmtree(root / RUN)
    fresh.rename(root / RUN)
    assert run_status(root / RUN).state == "complete"


def another_original(root: Path) -> None:
    make_input(root / "other.pdf", "OTHER", count=3).replace(root / "source.pdf")


def edited_plan(root: Path) -> None:
    path = root / "host" / "job" / "plan.json"
    plan = json.loads(path.read_bytes())
    plan["exclusions"][0]["reason"] = "another reason"
    path.write_text(json.dumps(plan))


def other_acknowledgement(root: Path) -> None:
    path = acknowledgement(root)
    record = json.loads(path.read_bytes())
    record["documents"] = ["0" * 64]
    path.write_text(json.dumps(record))


def failed(stage, code, action, **context):
    return {"outcome": "failed", "stage": stage, "code": code, "action": action, "context": context}


def rejected(stage, code, **context):
    return {**failed(stage, code, "correct", **context), "outcome": "rejected"}


def stopped(stage, reason):
    return {"outcome": "stopped", "stage": stage, "reason": reason}


# (damage to the restored backup, the one-line outcome of the next start)
FAIL_CLOSED = {
    "original-missing": (
        lambda root: (root / "source.pdf").unlink(),
        failed("accept", "IO_ERROR", "operator", errno="ENOENT"),
    ),
    "original-replaced": (
        another_original,
        rejected("review", "PLAN_STALE", input=1),
    ),
    "plan-edited": (edited_plan, rejected("accept", "PLAN_INVALID")),
    "receipt-missing": (
        lambda root: (root / RUN / "COMPLETE").unlink(),
        stopped("process", "run is blocked: complete_invalid"),
    ),
    "output-damaged": (
        lambda root: flip(root / RUN / "result-1.pdf"),
        stopped("process", "run is blocked: complete_invalid"),
    ),
    "manifest-damaged": (
        lambda root: flip(root / RUN / "manifest.json"),
        stopped("process", "run is blocked: complete_invalid"),
    ),
    "journal-damaged": (
        lambda root: flip(root / RUN / ".spcap" / "journal.jsonl"),
        stopped("process", "run is blocked: journal_invalid"),
    ),
    "journal-missing": (
        lambda root: shutil.rmtree(root / RUN / ".spcap"),
        stopped("process", "run is blocked: complete_invalid"),
    ),
    "run-missing": (
        lambda root: shutil.rmtree(root / RUN),
        stopped("lease", "a job with published documents has no run directory"),
    ),
    "run-of-another-apply": (
        another_run,
        stopped("publish", "an acknowledgement for this plan names other documents"),
    ),
    "stored-document-damaged": (
        lambda root: flip(document(root)),
        stopped("publish", "stored document differs from its receipt"),
    ),
    "acknowledgement-of-other-documents": (
        other_acknowledgement,
        stopped("publish", "an acknowledgement for this plan names other documents"),
    ),
    "acknowledgement-truncated": (
        lambda root: truncate(acknowledgement(root)),
        stopped("publish", "the acknowledgement for this plan is unreadable"),
    ),
    "acknowledgement-not-text": (
        lambda root: acknowledgement(root).write_bytes(b"\xff\xfe\x00"),
        stopped("publish", "the acknowledgement for this plan is unreadable"),
    ),
}


@pytest.mark.parametrize("case", FAIL_CLOSED)
def test_a_damaged_backup_stops_without_changing_what_was_restored(restored, capsys, case):
    root, _ = restored
    damage, expected = FAIL_CLOSED[case]
    damage(root)
    before = snapshot(root)
    status, report = outcome(root, capsys)
    assert (status, report) == (1, expected)
    assert snapshot(root) == before  # no repair attempt, no second publication, no new run


@pytest.mark.parametrize(
    "missing,acknowledged",
    [
        (document, "kept"),
        (acknowledgement, "recorded"),
        (lambda root: root / "host" / "job" / "plan.json", "kept"),
    ],
    ids=["stored-document-missing", "acknowledgement-missing", "host-plan-missing"],
)
def test_host_state_that_verified_state_determines_is_restored(
    restored, capsys, missing, acknowledged
):
    """The verified run determines the store and the acknowledgement; the original and the
    fixed layout of this consumer determine its plan. Each comes back with the same bytes."""
    root, report = restored
    before = contents(root)
    missing(root).unlink()
    status, again = outcome(root, capsys)
    assert status == 0
    assert (again["processing"], again["acknowledgement"]) == ("kept", acknowledged)
    assert again["documents"] == report["documents"]
    assert contents(root) == before


def interrupted(source, workdir):
    workdir.mkdir()
    killed = launch(source, workdir, owner="capture", boundary="after-published-result-1.pdf")
    assert killed.returncode == -signal.SIGKILL, killed.stderr
    return workdir / "job" / "run"


def test_an_interrupted_run_is_finished_only_by_the_installation_that_started_it(
    source, tmp_path, monkeypatch, capsys
):
    workdir = tmp_path / "host"
    run = interrupted(source, workdir)
    original = sha256(source.read_bytes())
    before = snapshot(workdir)
    arguments = [str(source), str(workdir), "--isolation", limits.DEFAULT_MODE]

    with monkeypatch.context() as upgraded:
        upgraded.setattr(resume, "__version__", "9.9.9")
        assert neutral_consumer.main(arguments) == 1
        assert json.loads(capsys.readouterr().out) == {
            "outcome": "failed",
            "stage": "process",
            "code": "RESUME_MISMATCH",
            "action": "recover",
            "context": {},
        }
        assert snapshot(workdir) == before and run_status(run).state == "resumable"
        # The explicit alternative: a new run in a new directory, by the new installation.
        fresh = tmp_path / "host-after-upgrade"
        fresh.mkdir()
        report = start(source, fresh)
        assert report["processing"] == "applied"
        manifest = json.loads((fresh / "job" / "run" / "manifest.json").read_bytes())
        assert manifest["engine_versions"]["smartpaper_capture"] == "9.9.9"
        assert snapshot(workdir) == before

    # The retained original installation finishes the interrupted run.
    report = start(source, workdir)
    assert report["processing"] == "resumed"
    assert_published_once(source, workdir, original, report)


def test_a_run_completed_by_an_older_installation_stays_verifiable(source, tmp_path, monkeypatch):
    """Status and publication bind hashes, not the package version; only resume pins it."""
    workdir = tmp_path / "host"
    workdir.mkdir()
    original = sha256(source.read_bytes())
    with monkeypatch.context() as older:
        older.setattr(resume, "__version__", "0.1.0a19")
        first = start(source, workdir)
    manifest = json.loads((workdir / "job" / "run" / "manifest.json").read_bytes())
    assert manifest["engine_versions"]["smartpaper_capture"] == "0.1.0a19"
    before = snapshot(workdir)
    again = start(source, workdir)
    assert (again["processing"], again["acknowledgement"]) == ("kept", "kept")
    assert again["documents"] == first["documents"]
    assert snapshot(workdir) == before
    assert published(workdir)[0] == [f"{first['documents'][0]}.pdf"]
    assert_published_once(source, workdir, original, again)
