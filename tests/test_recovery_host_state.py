"""Before the reference consumer writes or removes anything, it checks what is there (#188).

Three properties: the original is never touched, the store never gains a second document,
and a start that stops because of the state it finds leaves the disk as it was. The host's
directories have a fixed layout, so everything in them is either known or a reason to stop.
Each case here asserts the refusal and a snapshot of every entry before and after.
"""

import errno
import json
import os
import shutil
import signal
from pathlib import Path

import pikepdf
import pytest
from feature_helpers import add_feature
from recovery_helpers import snapshot
from test_recovery_matrix import break_io, launch, published, start

from examples import neutral_consumer
from iceshelf_capture import limits
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.models_batch import CompletionV2
from iceshelf_capture.status import run_status

SHA = "0" * 64


def outcome(source, workdir, capsys) -> dict:
    """The one-line outcome of a start that must not succeed."""
    arguments = [str(source), str(workdir), "--isolation", limits.DEFAULT_MODE]
    assert neutral_consumer.main(arguments) == 1
    return json.loads(capsys.readouterr().out)


def stop(stage: str, reason: str) -> dict:
    return {"outcome": "stopped", "stage": stage, "reason": reason}


def killed_at(source, workdir, owner, boundary):
    workdir.mkdir()
    result = launch(source, workdir, owner=owner, boundary=boundary)
    assert result.returncode == -signal.SIGKILL, result.stderr


def run_of_another_start(source, tmp_path, *, boundary=None, other_than=None) -> Path:
    """A second run of the same source and plan, killed at ``boundary`` or complete.

    Output bytes depend on the second in which a run writes them (the PDF document ID), so
    two runs of one plan usually differ and are equal when both write in the same second.
    A complete run is therefore repeated until its document is not ``other_than``.
    """
    for attempt in range(8):
        other = tmp_path / f"other-host-{attempt}"
        run = other / "job" / "run"
        if boundary is not None:
            killed_at(source, other, "capture", boundary)
            return run
        other.mkdir()
        plan = neutral_consumer.accept(source, other / "job", limits.DEFAULT_MODE)
        apply_batch_plan(plan, [source], run, isolation=limits.DEFAULT_MODE)
        receipt = CompletionV2.model_validate_json((run / "COMPLETE").read_bytes())
        if receipt.outputs[0].sha256 != other_than:
            return run
    raise AssertionError("eight runs in a row wrote identical output bytes")


def replace_run(workdir: Path, run: Path) -> None:
    shutil.rmtree(workdir / "job" / "run")
    run.rename(workdir / "job" / "run")


# --- the original -----------------------------------------------------------------------


@pytest.mark.parametrize("placement", ["own-temporary-name", "symlink-to-it", "plain-file"])
def test_a_source_inside_the_work_directory_is_refused_and_stays(
    source, tmp_path, capsys, placement
):
    """The cleanup removes the host's ``job/.spdf-*`` files; an original with such a name was
    deleted before it was read. No name inside the work directory is safe for an original."""
    workdir = tmp_path / "host"
    (workdir / "job").mkdir(parents=True)
    inside = workdir / ("source.pdf" if placement == "plain-file" else "job/.spdf-ab12cd_3")
    data = source.read_bytes()
    inside.write_bytes(data)
    given = inside
    if placement == "symlink-to-it":
        given = tmp_path / "link.pdf"
        given.symlink_to(inside)
    before = snapshot(workdir)
    assert outcome(given, workdir, capsys) == stop(
        "lease", "the source lies inside the work directory"
    )
    assert inside.read_bytes() == data and snapshot(workdir) == before


def test_a_source_path_that_cannot_be_resolved_stops_the_job(tmp_path, capsys):
    loop = tmp_path / "loop.pdf"
    loop.symlink_to(loop)
    workdir = tmp_path / "host"
    workdir.mkdir()
    # A symlink loop is refused when the path is resolved or, on Python versions that resolve
    # it leniently, when the file is opened; either way without a traceback or a write.
    assert outcome(loop, workdir, capsys) in (
        stop("lease", "the source path cannot be resolved"),
        {
            "outcome": "failed",
            "stage": "accept",
            "code": "IO_ERROR",
            "action": "operator",
            "context": {"errno": "ELOOP"},
        },
    )
    assert snapshot(workdir) == {}


def test_a_missing_work_directory_is_not_created(source, tmp_path, capsys):
    """The work directory is the host's own; a start does not invent one."""
    workdir = tmp_path / "missing" / "host"
    assert outcome(source, workdir, capsys) == {
        "outcome": "failed",
        "stage": "lease",
        "code": "IO_ERROR",
        "action": "operator",
        "context": {"errno": "ENOENT"},
    }
    assert not (tmp_path / "missing").exists()


# --- the layout of the host's directories ------------------------------------------------

UNKNOWN_ENTRIES = [
    ("store", ".keep"),
    ("store", f".{SHA}.pdf"),  # a document hidden by a leading dot
    ("store", f"{SHA}.PDF"),
    ("store", f"{SHA.replace('0', 'A')}.pdf"),
    ("store", "moved"),  # a subdirectory, which could hold a document
    ("acknowledged", f".{SHA}.json"),
    ("acknowledged", "notes.txt"),
    ("job", ".spdf-operator_backup"),  # like the host's temporary name, but not one
    ("job", "plan.json.bak"),
]


@pytest.mark.parametrize("directory,name", UNKNOWN_ENTRIES)
def test_an_entry_the_host_did_not_create_stops_the_job_and_stays(
    source, tmp_path, capsys, directory, name
):
    """A whitelist: a published document under another spelling of its name is not overlooked,
    and a file that merely resembles the host's temporary files is not removed."""
    workdir = tmp_path / "host"
    start(source, workdir)
    entry = workdir / directory / name
    if name == "moved":
        entry.mkdir()
    else:
        entry.write_bytes(b"not this host's")
    before = snapshot(workdir)
    assert outcome(source, workdir, capsys) == stop(
        "lease", f"the host directory '{directory}' holds an entry this host did not create"
    )
    assert snapshot(workdir) == before


def expected_names(workdir: Path) -> dict[str, Path]:
    (document,) = (workdir / "store").iterdir()
    (record,) = (workdir / "acknowledged").iterdir()
    return {"store": document, "acknowledged": record, "job": workdir / "job" / "plan.json"}


@pytest.mark.parametrize("directory", ["store", "acknowledged", "job"])
@pytest.mark.parametrize("kind", ["dangling-symlink", "symlink-to-the-file", "directory"])
def test_an_expected_name_that_is_not_a_regular_file_stops_the_job(
    source, tmp_path, capsys, directory, kind
):
    """A dangling symlink under the acknowledgement's name looked like "not acknowledged yet":
    the document was stored and only the exclusive write of the record failed."""
    workdir = tmp_path / "host"
    start(source, workdir)
    entry = expected_names(workdir)[directory]
    elsewhere = tmp_path / "moved-away"
    entry.rename(elsewhere)
    if kind == "dangling-symlink":
        entry.symlink_to(tmp_path / "absent")
    elif kind == "symlink-to-the-file":
        entry.symlink_to(elsewhere)
    else:
        entry.mkdir()
    before = snapshot(workdir)
    assert outcome(source, workdir, capsys) == stop(
        "lease", f"an entry of the host directory '{directory}' is not a regular file"
    )
    assert snapshot(workdir) == before and elsewhere.exists()


@pytest.mark.parametrize("directory", ["store", "acknowledged", "job"])
@pytest.mark.parametrize("kind", ["file", "fifo", "symlink"])
def test_a_host_directory_of_another_type_stops_the_job(source, tmp_path, capsys, directory, kind):
    """Cleanup or publication through a symlink could reach the run directory or any other
    place; a file or a FIFO under the name looked like an empty directory."""
    workdir = tmp_path / "host"
    workdir.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    victim = elsewhere / (f".{SHA}.tmp" if directory == "store" else ".spdf-ab12cd_3")
    victim.write_bytes(b"evidence")
    path = workdir / directory
    if kind == "file":
        path.write_bytes(b"")
    elif kind == "fifo":
        os.mkfifo(path)
    else:
        path.symlink_to(elsewhere, target_is_directory=True)
    before = snapshot(workdir)
    reason = "is a symlink" if kind == "symlink" else "is not a directory"
    assert outcome(source, workdir, capsys) == stop(
        "lease", f"the host directory '{directory}' {reason}"
    )
    assert snapshot(workdir) == before and victim.read_bytes() == b"evidence"


@pytest.mark.parametrize("kind", ["dangling-symlink", "file"])
def test_a_run_path_that_is_not_a_directory_stops_before_a_plan_is_written(
    source, tmp_path, capsys, kind
):
    workdir = tmp_path / "host"
    (workdir / "job").mkdir(parents=True)
    run = workdir / "job" / "run"
    if kind == "file":
        run.write_bytes(b"")
    else:
        run.symlink_to(tmp_path / "absent")
    before = snapshot(workdir)
    assert outcome(source, workdir, capsys) == stop("lease", "the run directory is not a directory")
    assert snapshot(workdir) == before


# --- what is published is what the receipt names ---------------------------------------


def test_an_unacknowledged_document_blocks_the_output_of_another_run(source, tmp_path, capsys):
    """Publication died after it stored the document. The run was then replaced by another
    valid run of the same plan, whose output has other bytes. Publishing from it would leave
    two documents; the stored one has to match the receipt first."""
    workdir = tmp_path / "host"
    killed_at(source, workdir, "host", "document-stored")
    (first,) = [path for path in (workdir / "store").iterdir() if path.suffix == ".pdf"]
    replace_run(workdir, run_of_another_start(source, tmp_path, other_than=first.stem))
    assert run_status(workdir / "job" / "run").state == "complete"
    assert outcome(source, workdir, capsys) == stop(
        "publish", "the store holds a document that the receipt does not name"
    )
    assert published(workdir) == ([first.name], [])


def test_a_second_run_with_the_same_output_bytes_is_the_same_document(source, tmp_path):
    """The comparison is by hash. A run directory that holds the same bytes, here a copy as a
    restore produces it, continues from its receipt without a second document."""
    workdir = tmp_path / "host"
    first = start(source, workdir)
    copy = tmp_path / "copy-of-run"
    shutil.copytree(workdir / "job" / "run", copy)
    replace_run(workdir, copy)
    again = start(source, workdir)
    assert (again["processing"], again["acknowledgement"]) == ("kept", "kept")
    assert again["documents"] == first["documents"]
    assert published(workdir)[0] == [f"{first['documents'][0]}.pdf"]


def test_published_documents_block_the_resume_of_an_unfinished_run(source, tmp_path, capsys):
    """A run without a receipt has published nothing. If documents exist anyway, finishing
    that run would usually produce other bytes than theirs."""
    workdir = tmp_path / "host"
    start(source, workdir)
    replace_run(
        workdir, run_of_another_start(source, tmp_path, boundary="after-published-result-1.pdf")
    )
    assert run_status(workdir / "job" / "run").state == "resumable"
    before = snapshot(workdir)
    assert outcome(source, workdir, capsys) == stop(
        "lease", "a job with published documents has an unfinished run"
    )
    assert snapshot(workdir) == before


def test_publication_without_a_run_stops_before_a_plan_is_written(source, tmp_path, capsys):
    """Only the store and the acknowledgement came back from a backup. Nothing is derived or
    written for a job whose published documents no run accounts for."""
    workdir = tmp_path / "host"
    start(source, workdir)
    shutil.rmtree(workdir / "job")
    before = snapshot(workdir)
    assert outcome(source, workdir, capsys) == stop(
        "lease", "a job with published documents has no run directory"
    )
    assert snapshot(workdir) == before


def test_an_acknowledgement_of_another_plan_stops_the_job_before_it_writes(
    source, tmp_path, capsys
):
    workdir = tmp_path / "host"
    killed_at(source, workdir, "capture", "after-published-COMPLETE")
    (workdir / "acknowledged").mkdir()
    (workdir / "acknowledged" / f"{SHA}.json").write_text("{}")
    before = snapshot(workdir)
    assert outcome(source, workdir, capsys) == stop(
        "publish", "the host holds an acknowledgement of another plan"
    )
    assert snapshot(workdir) == before


def test_a_second_document_beside_an_acknowledged_one_stops_the_job(source, tmp_path, capsys):
    workdir = tmp_path / "host"
    start(source, workdir)
    (workdir / "store" / f"{'1' * 64}.pdf").write_bytes(b"%PDF-1.7 another document")
    before = snapshot(workdir)
    assert outcome(source, workdir, capsys) == stop(
        "publish", "the store holds a document that the receipt does not name"
    )
    assert snapshot(workdir) == before


def test_a_stored_document_with_other_content_stops_before_a_directory_is_created(
    source, tmp_path, capsys
):
    workdir = tmp_path / "host"
    killed_at(source, workdir, "capture", "after-published-COMPLETE")
    receipt = CompletionV2.model_validate_json((workdir / "job/run/COMPLETE").read_bytes())
    (workdir / "store").mkdir()
    (workdir / "store" / f"{receipt.outputs[0].sha256}.pdf").write_bytes(b"other content")
    before = snapshot(workdir)
    assert outcome(source, workdir, capsys) == stop(
        "publish", "stored document differs from its receipt"
    )
    assert snapshot(workdir) == before and not (workdir / "acknowledged").exists()


# --- the host's plan ---------------------------------------------------------------------


def test_a_start_that_stops_at_a_blocked_run_writes_no_plan(source, tmp_path, capsys):
    """The host's plan is stored when a run is about to start, not on the way to a refusal."""
    workdir = tmp_path / "host"
    reserved = workdir / "job" / "run" / ".spcap"
    reserved.mkdir(parents=True)
    (reserved / "lock").touch()
    before = snapshot(workdir)
    assert outcome(source, workdir, capsys) == stop("process", "run is blocked: journal_missing")
    assert snapshot(workdir) == before


def test_a_lost_plan_is_not_rewritten_when_the_publication_is_refused(source, tmp_path, capsys):
    workdir = tmp_path / "host"
    start(source, workdir)
    (workdir / "job" / "plan.json").unlink()
    (workdir / "store" / f"{'1' * 64}.pdf").write_bytes(b"%PDF-1.7 another document")
    before = snapshot(workdir)
    assert outcome(source, workdir, capsys) == stop(
        "publish", "the store holds a document that the receipt does not name"
    )
    assert snapshot(workdir) == before


def test_a_lost_plan_is_restored_before_anything_is_published(
    source, tmp_path, capsys, monkeypatch
):
    """If the plan cannot be written, for example into a read-only job directory, nothing of
    the publication exists yet. It used to be restored last, after a successful publication."""
    workdir = tmp_path / "host"
    killed_at(source, workdir, "capture", "after-published-COMPLETE")
    (workdir / "job" / "plan.json").unlink()
    with monkeypatch.context() as patch:
        break_io(patch, "link", r"/job/plan\.json$", errno.EACCES)
        assert outcome(source, workdir, capsys) == {
            "outcome": "failed",
            "stage": "publish",
            "code": "IO_ERROR",
            "action": "operator",
            "context": {"errno": "EACCES"},
        }
    assert published(workdir) == ([], [])
    assert not (workdir / "store").exists() and not (workdir / "acknowledged").exists()
    report = start(source, workdir)
    assert (report["processing"], report["acknowledgement"]) == ("kept", "recorded")
    assert (workdir / "job" / "plan.json").is_file()


def test_a_source_that_apply_would_refuse_is_rejected_before_a_plan_is_stored(tmp_path, capsys):
    """A form field on the page that this job repeats: Apply refuses it. A plan built from
    the inventory alone was stored first; planning from the file refuses it right away."""
    source = tmp_path / "form.pdf"
    with pikepdf.Pdf.new() as pdf:
        for _ in range(3):
            pdf.add_blank_page(page_size=(300, 400))
        add_feature(pdf, "widget")
        pdf.save(source)
    workdir = tmp_path / "host"
    workdir.mkdir()
    assert outcome(source, workdir, capsys) == {
        "outcome": "rejected",
        "stage": "accept",
        "code": "UNSUPPORTED_FEATURE",
        "action": "correct",
        "context": {},
    }
    assert snapshot(workdir) == {}
