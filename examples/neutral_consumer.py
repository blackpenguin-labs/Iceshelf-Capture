"""A minimal host application for Iceshelf Capture that is not Iceshelf (#186).

The host owns its work directory, its document store, and its acknowledgements. Capture owns
inspection, the plan, the isolated transformation, and the completion receipt. The flow uses
only the supported imports of docs/consumer-contract.md:

    python neutral_consumer.py SOURCE.pdf WORKDIR [--isolation strict]

SOURCE needs at least three pages, is only read, and lies outside WORKDIR, which has to
exist. The job drops page 2 with a reason and repeats page 1 as an explicit copy, so both
accounting cases appear in one output. Running the command again on the same WORKDIR continues
where the job stands: an interrupted run is resumed, a completed run is not applied again, and
a document is published once.
One JSON line reports the outcome without document text or paths; the exit status is 0 on success.
"""

import argparse
import fcntl
import json
import os
import re
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from iceshelf_capture import __version__
from iceshelf_capture.batch_compose import create_batch_plan
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.core import (
    CaptureError,
    check_plan,
    inspect_pdf,
    parse_layout,
    parse_plan,
    plan_source_hashes,
    sha256,
    source_sha256,
    write_new_json,
)
from iceshelf_capture.diagnostics import error_report
from iceshelf_capture.limits import IsolationMode
from iceshelf_capture.models_batch import CompletionV2, PlanV3
from iceshelf_capture.status import run_status

EXCLUSION_REASON = "excluded by the operator"


class HostError(Exception):
    """The host must not continue: a state that needs an operator, not a retry."""


def checkpoint(name: str) -> None:
    """A host step named ``name`` has just become durable.

    It does nothing here. A recovery test replaces it to end the process or to fail at
    exactly this boundary, which is how a host proves that a crash at any of its own steps
    loses and duplicates nothing (docs/recovery.md).
    """


@contextmanager
def job_lock(workdir: Path) -> Iterator[None]:
    """The host's lease: one start works on a job at a time.

    Leases are the host's business, not Capture's. Without one, two starts could both store
    the same document and overwrite each other's unfinished file. The lock is held on the
    work directory itself and released by the kernel when its holder dies.
    """
    descriptor = os.open(workdir, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise HostError("another worker holds this job") from None
        yield
    finally:
        os.close(descriptor)


def refuse_source_inside(source: Path, workdir: Path) -> None:
    """The original must lie outside the work directory, also when it is reached by a symlink.

    The host creates, links, and cleans up files in its work directory. No name in there is a
    safe place for an original, so an overlap is refused before anything is created or removed.
    """
    try:
        inside = source.resolve().is_relative_to(workdir.resolve())
    except (OSError, RuntimeError):  # a symlink loop, depending on the Python version
        raise HostError("the source path cannot be resolved") from None
    if inside:
        raise HostError("the source lies inside the work directory")


# The fixed layout of the host's own directories. A start that finds anything else in them
# stops without touching it: a whitelist cannot overlook a document under another spelling
# of its name, and it never mistakes a foreign file for one of the host's unfinished files.
#   job/           plan.json, run/ (Capture's directory), write_new_json's temporary file
#   store/         <sha256>.pdf, the private file of a document that is being stored
#   acknowledged/  <plan digest>.json, write_new_json's temporary file
JSON_TEMPORARY = re.compile(r"\.spdf-[a-z0-9_]{8}")  # tempfile's eight random characters
DOCUMENT = re.compile(r"[0-9a-f]{64}\.pdf")
RECORD = re.compile(r"[0-9a-f]{64}\.json")
LAYOUT = {  # directory: (what the host keeps there, what it leaves when it dies)
    "job": (re.compile(r"plan\.json"), JSON_TEMPORARY),
    "store": (DOCUMENT, re.compile(r"\.[0-9a-f]{64}\.tmp")),
    "acknowledged": (RECORD, JSON_TEMPORARY),
}


def regular_file(path: Path) -> bool:
    """Whether ``path`` itself is a regular file; a symlink, also a dangling one, is not."""
    return path.is_file() and not path.is_symlink()


def check_layout(workdir: Path) -> list[Path]:
    """Refuse whatever this host did not create; returns its own unfinished files.

    Read-only. The lease gives exclusivity, not ownership, so a name that only resembles the
    host's is foreign, and a directory or an entry of another type (a symlink could lead into
    the run directory or anywhere else) stops the job. Capture's run directory is not entered.
    """
    unfinished = []
    for name, (kept, temporary) in LAYOUT.items():
        directory = workdir / name
        if directory.is_symlink():
            raise HostError(f"the host directory '{name}' is a symlink")
        if not directory.exists():
            continue
        if not directory.is_dir():
            raise HostError(f"the host directory '{name}' is not a directory")
        for path in directory.iterdir():
            if name == "job" and path.name == "run":
                if path.is_symlink() or not path.is_dir():
                    raise HostError("the run directory is not a directory")
            elif kept.fullmatch(path.name) or temporary.fullmatch(path.name):
                if not regular_file(path):
                    raise HostError(
                        f"an entry of the host directory '{name}' is not a regular file"
                    )
                if temporary.fullmatch(path.name):
                    unfinished.append(path)
            else:
                raise HostError(
                    f"the host directory '{name}' holds an entry this host did not create"
                )
    return unfinished


def sweep(workdir: Path) -> None:
    """Remove this host's own unfinished files, which a crash can leave behind.

    Nothing is removed unless the whole layout is as the host left it.
    """
    for path in check_layout(workdir):
        path.unlink()


def names(directory: Path, pattern: re.Pattern[str]) -> set[str]:
    """The entries of ``directory`` with a name of the given kind."""
    if not directory.is_dir():
        return set()
    return {path.name for path in directory.iterdir() if pattern.fullmatch(path.name)}


def read_plan(job: Path) -> PlanV3:
    plan = parse_plan((job / "plan.json").read_bytes())
    if not isinstance(plan, PlanV3):
        raise HostError("unexpected plan schema")
    return plan


def derive_plan(source: Path, isolation: IsolationMode) -> PlanV3:
    """Inspect the source and build this host's explicit plan from the file; nothing is written.

    Planning from the file, not from the inventory alone, also checks what Apply would refuse
    for this layout, for example a page with a form field that is used twice. A source that
    cannot be processed is therefore rejected here, before the host stores anything.
    """
    inventory = inspect_pdf(source, isolation=isolation)
    count = inventory.source.page_count
    if count < 3:
        raise HostError("the example needs a source with at least three pages")
    kept = [f"1:{number}" for number in range(1, count + 1) if number != 2]
    layout = parse_layout(
        json.dumps(
            {
                "schema_version": "layout/1",
                "outputs": [{"pages": [*kept, "1:1+copy"]}],
                "exclusions": [{"page": "1:2", "reason": EXCLUSION_REASON}],
            }
        ).encode()
    )
    plan = create_batch_plan([source], layout, isolation=isolation)
    if not isinstance(plan, PlanV3):
        raise HostError("unexpected plan schema")
    return plan


def store_plan(job: Path, plan: PlanV3) -> None:
    """Make the plan durable under the host's name; an existing file is never replaced."""
    job.mkdir(parents=True, exist_ok=True)
    write_new_json(job / "plan.json", plan.model_dump(mode="json"))
    checkpoint("plan-stored")


def accept(source: Path, job: Path, isolation: IsolationMode) -> PlanV3:
    """Inspect the source and store an explicit plan; an existing plan is kept, never replaced."""
    if (job / "plan.json").exists():
        return read_plan(job)
    plan = derive_plan(source, isolation)
    store_plan(job, plan)
    return plan


def review(source: Path, plan: PlanV3, isolation: IsolationMode) -> str:
    """Bind the stored plan to the source as it is now; a changed source rejects the plan."""
    check_plan(plan, [inspect_pdf(source, isolation=isolation)])
    (source_sha256,) = plan_source_hashes(plan)
    return source_sha256


def process(source: Path, job: Path, plan: PlanV3, isolation: IsolationMode) -> str:
    """Bring the run to its receipt. Returns how: ``applied``, ``resumed``, or ``kept``."""
    run = job / "run"
    if not run.exists():
        apply_batch_plan(plan, [source], run, isolation=isolation)
        return "applied"
    status = run_status(run)
    if status.state == "complete":
        return "kept"
    if status.state == "resumable":
        apply_batch_plan(plan, [source], run, isolation=isolation, resume=True)
        return "resumed"
    raise HostError(f"run is blocked: {status.reason}")


def verify(job: Path, plan: PlanV3) -> tuple[CompletionV2, dict]:
    """Accept a result only through its receipt, then check that every page is accounted for."""
    run = job / "run"
    status = run_status(run)
    if status.state != "complete":
        raise HostError(f"run is not complete: {status.reason}")
    receipt = CompletionV2.model_validate_json((run / "COMPLETE").read_bytes())
    manifest_bytes = (run / "manifest.json").read_bytes()
    if receipt.plan_digest != plan.plan_digest or receipt.manifest_sha256 != sha256(manifest_bytes):
        raise HostError("receipt does not bind this plan and manifest")
    for output in receipt.outputs:
        if sha256((run / output.file_name).read_bytes()) != output.sha256:
            raise HostError("output differs from its receipt")
    manifest = json.loads(manifest_bytes)
    pages = [page for output in manifest["outputs"] for page in output["pages"]]
    used = [page["source_page_id"] for page in pages]
    excluded = [item["source_page_id"] for item in manifest["excluded"]]
    expected = {
        f"{item.input_id}:page:{number}"
        for item in plan.inputs
        for number in range(1, item.source.page_count + 1)
    }
    occurrences = [page["occurrence_id"] for page in pages]
    copies = sum(1 for page in pages if page["is_copy"])
    if (
        set(used) | set(excluded) != expected
        or set(used) & set(excluded)
        or len(set(occurrences)) != len(occurrences)
        or len(used) - len(set(used)) != copies
    ):
        raise HostError("page accounting is incomplete")
    accounting = {
        "source_pages": len(expected),
        "output_occurrences": len(occurrences),
        "explicit_copies": copies,
        "excluded": len(excluded),
    }
    return receipt, accounting


@dataclass(frozen=True)
class Publication:
    """What a start is about to publish, after every comparison with what is already there."""

    store: Path
    acknowledged: Path
    record_path: Path
    record: dict
    recorded: bool
    documents: tuple[tuple[Path, bytes], ...]


def check_publication(
    job: Path, workdir: Path, receipt: CompletionV2, source_sha256: str
) -> Publication:
    """Compare what this host already published with the receipt. Nothing is written.

    Whatever is published has to be exactly what this receipt names. Otherwise a run with
    other output bytes, for example a second run of the same plan, would add a second
    document beside the first, also when the first was stored and never acknowledged.
    """
    store, acknowledged = workdir / "store", workdir / "acknowledged"
    record = {
        "plan_digest": receipt.plan_digest,
        "manifest_sha256": receipt.manifest_sha256,
        "source_sha256": source_sha256,
        "documents": [output.sha256 for output in receipt.outputs],
    }
    path = acknowledged / f"{receipt.plan_digest}.json"
    recorded = path.exists()
    if recorded:
        try:
            existing = json.loads(path.read_bytes())
        except ValueError:
            raise HostError("the acknowledgement for this plan is unreadable") from None
        if existing != record:
            raise HostError("an acknowledgement for this plan names other documents")
    if names(acknowledged, RECORD) - {path.name}:
        raise HostError("the host holds an acknowledgement of another plan")
    if names(store, DOCUMENT) - {f"{output.sha256}.pdf" for output in receipt.outputs}:
        raise HostError("the store holds a document that the receipt does not name")
    documents = []
    for output in receipt.outputs:
        data = (job / "run" / output.file_name).read_bytes()
        if sha256(data) != output.sha256:
            raise HostError("output differs from its receipt")
        target = store / f"{output.sha256}.pdf"
        if target.exists() and sha256(target.read_bytes()) != output.sha256:
            raise HostError("stored document differs from its receipt")
        documents.append((target, data))
    return Publication(store, acknowledged, path, record, recorded, tuple(documents))


def write_publication(publication: Publication) -> str:
    """The host's own step: store each output once under its hash, then acknowledge."""
    publication.store.mkdir(exist_ok=True)
    publication.acknowledged.mkdir(exist_ok=True)
    for target, data in publication.documents:
        if not target.exists():
            # Complete the file under a private name first: a crash leaves no partial document,
            # and the exclusive link never replaces one that is already stored.
            temporary = target.with_name(f".{target.stem}.tmp")
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                written = 0
                while written < len(data):
                    written += os.write(descriptor, data[written:])
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            checkpoint("document-written")
            try:
                os.link(temporary, target)
            except FileExistsError:
                pass
            checkpoint("document-stored")
            temporary.unlink()
            if sha256(target.read_bytes()) != sha256(data):
                raise HostError("stored document differs from its receipt")
    checkpoint("documents-stored")
    if publication.recorded:
        return "kept"
    write_new_json(publication.record_path, publication.record)
    checkpoint("acknowledged")
    return "recorded"


def publish(job: Path, workdir: Path, receipt: CompletionV2, source_sha256: str) -> str:
    """Check, then write: the two halves that ``run`` separates by its last other steps."""
    return write_publication(check_publication(job, workdir, receipt, source_sha256))


def refuse_publication_without_receipt(workdir: Path) -> None:
    """Stop when this host published something and the run has no receipt for it.

    Publication follows the receipt, so a stored document or an acknowledgement beside a
    missing or unfinished run cannot be that run's. The output of a new Apply or a resume is
    another document unless it happens to have the same bytes, which depend on the time of
    the run. A blocked run stops in ``process``; a complete one is compared with what is
    published in ``publish``.
    """
    if not (names(workdir / "store", DOCUMENT) or names(workdir / "acknowledged", RECORD)):
        return
    run = workdir / "job" / "run"
    if not run.exists():
        raise HostError("a job with published documents has no run directory")
    if run_status(run).state == "resumable":
        raise HostError("a job with published documents has an unfinished run")


def run(
    source: Path,
    workdir: Path,
    *,
    isolation: IsolationMode = "strict",
    stages: list[str] | None = None,
) -> dict:
    """One start of the job. ``stages`` receives each step as it begins, so a caller can
    name the step that failed."""
    stages = [] if stages is None else stages
    stages.append("lease")
    refuse_source_inside(source, workdir)
    with job_lock(workdir):  # the work directory has to exist: a start does not invent one
        # Validate the source before cleanup. A read failure belongs to request acceptance.
        try:
            original = source_sha256(source)
        except (CaptureError, OSError):
            stages.append("accept")
            raise
        sweep(workdir)
        refuse_publication_without_receipt(workdir)
        return _run(source, workdir, isolation, stages, original)


def _run(
    source: Path, workdir: Path, isolation: IsolationMode, stages: list[str], original: str
) -> dict:
    stages.append("accept")
    job = workdir / "job"
    stored = (job / "plan.json").exists()
    plan = read_plan(job) if stored else derive_plan(source, isolation)
    stages.append("review")
    planned_sha256 = review(source, plan, isolation)
    if planned_sha256 != original:
        raise HostError("the original changed during the job")
    stages.append("process")
    if not stored and not (job / "run").exists():
        store_plan(job, plan)  # durable before a new run starts
        stored = True
    processing = process(source, job, plan, isolation)
    stages.append("verify")
    receipt, accounting = verify(job, plan)
    stages.append("publish")
    publication = check_publication(job, workdir, receipt, planned_sha256)
    if source_sha256(source) != original:
        raise HostError("the original changed during the job")
    if not stored:
        # The host's copy was lost. The verified receipt binds exactly this plan and every
        # comparison passed, so no refusal can follow; and nothing is published yet, so a
        # failure of this write leaves no document behind.
        store_plan(job, plan)
    acknowledgement = write_publication(publication)
    return {
        "capture_version": __version__,
        "isolation": isolation,
        "plan_schema": plan.schema_version,
        "plan_digest": plan.plan_digest,
        "processing": processing,
        "run_state": "complete",
        "receipt_schema": receipt.schema_version,
        "accounting": accounting,
        "documents": [output.sha256 for output in receipt.outputs],
        "acknowledgement": acknowledgement,
        "original_unchanged": True,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("source", type=Path, help="PDF with at least three pages; never modified")
    parser.add_argument("workdir", type=Path, help="existing directory owned by this application")
    parser.add_argument("--isolation", choices=("strict", "limits-only"), default="strict")
    arguments = parser.parse_args(argv)
    stages: list[str] = []
    try:
        report = run(
            arguments.source, arguments.workdir, isolation=arguments.isolation, stages=stages
        )
    except HostError as error:
        print(json.dumps({"outcome": "stopped", "stage": stages[-1], "reason": str(error)}))
        return 1
    except (CaptureError, OSError) as error:
        # error/1: a host decides by code and action and never prints an exception's text,
        # which can carry a path. "rejected" means the request itself has to change.
        report = error_report(error)
        outcome = "rejected" if report.action == "correct" else "failed"
        print(
            json.dumps(
                {
                    "outcome": outcome,
                    "stage": stages[-1],
                    "code": report.code,
                    "action": report.action,
                    "context": report.context,
                }
            )
        )
        return 1
    print(json.dumps({"outcome": "published", **report}, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
