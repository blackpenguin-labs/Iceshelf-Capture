"""One-job device producer: private downloads, positive acceptance, durable handover."""

import errno
import math
import os
import threading
import time
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from pathlib import Path

from iceshelf_capture import limits, pdf_io, worker_runner
from iceshelf_capture.errors import CaptureError, IsolationError
from iceshelf_capture.escl_protocol import (
    A4_REGION,
    ADF_FAULTS,
    ADF_SAFE,
    JOB_MAY_REMAIN,
    TERMINAL,
    Client,
    ProtocolError,
    ScanRegion,
    Waiting,
    scan_settings,
    start_helper_thread,
)
from iceshelf_capture.escl_stop import StopRequest, StopRequested
from iceshelf_capture.intake_snapshot import identity_of
from iceshelf_capture.intake_store import exclusive_lock, fsync_directory
from iceshelf_capture.models_escl import EXIT_CODES, LOCK_EXIT_CODE, EsclReport, ObservedJob
from iceshelf_capture.models_promote import PromoteReceipt
from iceshelf_capture.promote_move import DIR_FLAGS, Handover, list_directory, new_id, rename
from iceshelf_capture.publication import sha256
from iceshelf_capture.resume import fault_point

LOCK_MESSAGE = "Another eSCL pull holds this state."


def describe(exc: Exception) -> str:
    """Report text for an exception, published group-readable: never a host path.

    OS errors appear as their errno name and isolation errors as their code. Other
    ``CaptureError`` messages are fixed strings of this package (checked: none embeds an
    absolute path) and stay readable; any other exception shows only its type name.
    """
    if isinstance(exc, OSError):
        return errno.errorcode.get(exc.errno, "EIO")
    if isinstance(exc, IsolationError):
        return exc.code
    if isinstance(exc, CaptureError):
        return str(exc)
    return type(exc).__name__


@contextmanager
def layout(spool: Path, state: Path):
    """Hold the state lock and no-follow directory descriptors through recovery and job."""
    spool, state = spool.resolve(strict=True), state.resolve(strict=True)
    if (
        not spool.is_dir()
        or not state.is_dir()
        or spool == state
        or spool in state.parents
        or state in spool.parents
    ):
        raise CaptureError("Spool and state must be existing, distinct, non-nested directories.")
    if spool.stat().st_dev != state.stat().st_dev:
        raise CaptureError("Spool and state must be on the same filesystem.")
    with ExitStack() as stack:
        stack.enter_context(exclusive_lock(state / "lock", LOCK_MESSAGE))
        descriptors = []
        for path in (spool, state):
            fd = os.open(path, DIR_FLAGS)
            stack.callback(os.close, fd)
            descriptors.append(fd)
        spool_fd, state_fd = descriptors
        children = []
        for name in ("downloads", "receipts", "quarantine"):
            try:
                os.mkdir(name, 0o700, dir_fd=state_fd)
            except FileExistsError:
                pass
            fd = os.open(name, DIR_FLAGS, dir_fd=state_fd)
            stack.callback(os.close, fd)
            if os.fstat(fd).st_dev != os.fstat(spool_fd).st_dev:
                raise CaptureError("All eSCL directories must be on the same filesystem.")
            if os.fstat(fd).st_mode & 0o077:
                raise CaptureError("eSCL state subdirectories must be private (0700).")
            children.append(fd)
        fsync_directory(state_fd)
        staging, receipts, quarantine = children
        handover = Handover(staging, spool_fd, receipts, quarantine, after_move=None)
        recovered = handover.recover()
        for name in list_directory(staging):
            if name.startswith(".download-"):
                os.unlink(name, dir_fd=staging)
            else:
                identity = identity_of(os.stat(name, dir_fd=staging, follow_symlinks=False))
                recovered.append(handover.quarantine_file(name, identity, "interrupted"))
        fsync_directory(staging)
        yield staging, handover, recovered


class Evidence:
    def __init__(self, client: Client, job: str, interval: float):
        self.client, self.job, self.interval = client, job, interval
        self.adf: list[str] = []
        self.jobs: list[ObservedJob] = []
        self.errors: list[Exception] = []
        self.stop = threading.Event()
        self.ended = threading.Event()
        self.thread = threading.Thread(target=self.poll, name="escl-status", daemon=True)

    def observe(self, waiting: Waiting = nullcontext):
        status = self.client.status(waiting)
        self.adf.append(status.adf_state)
        matches = [job for job in status.jobs if self.client.job_path(job.uri) == self.job]
        if len(matches) > 1:
            raise ProtocolError("Duplicate JobInfo for this job.")
        if matches:
            job = matches[0]
            self.jobs.append(ObservedJob(state=job.state, images_completed=job.images_completed))

    def poll(self):
        try:
            while not self.stop.is_set():
                self.observe()
                self.stop.wait(self.interval)
        except Exception as exc:
            self.errors.append(exc)
        finally:
            self.ended.set()

    def wait_for_poller(self, waiting: Waiting):
        """Wait in ``sleep``: a stop raised inside a ``threading`` wait breaks its lock."""
        with waiting():
            while not self.ended.is_set():
                time.sleep(0.01)

    def finish(self, waiting: Waiting = nullcontext):
        self.stop.set()
        self.wait_for_poller(waiting)
        self.thread.join()
        if self.errors:
            raise self.errors[0]
        deadline = time.monotonic() + self.client.timeout
        while True:
            self.observe(waiting)
            if self.jobs and self.jobs[-1].state in TERMINAL:
                return
            if time.monotonic() >= deadline:
                raise ProtocolError("Final JobInfo did not become terminal.")
            with waiting():
                time.sleep(min(self.interval, max(0, deadline - time.monotonic())))


# One job's retention bound: a rejected job keeps at most these bytes and documents.
# The budget equals the single-input limit (ADR 0004: 0.57-0.67 MB per page, so a
# 50-sheet duplex stack of 100 pages is about 57-67 MB in one PDF).
MAX_JOB_BYTES = 128 * 1024 * 1024
MAX_JOB_DOCUMENTS = 2


def download(
    client: Client, job: str, staging: int, sizes: list[int], waiting: Waiting = nullcontext
) -> list[str]:
    names = []
    path = job + "/NextDocument"
    while True:
        with client.request("GET", path, document=True, waiting=waiting) as response:
            if response.status == 404:
                return names
            if response.status != 200:
                raise ProtocolError(f"NextDocument returned HTTP {response.status}.")
            if len(names) >= MAX_JOB_DOCUMENTS or sum(sizes) >= MAX_JOB_BYTES:
                # The device offers another body, but this job's budget is spent.
                raise DocumentCount("Job document or byte budget reached; body not stored.")
            name = new_id() + ".pdf"
            temporary = ".download-" + name
            fd = os.open(
                temporary,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=staging,
            )
            total = 0
            try:
                with os.fdopen(fd, "wb") as stream:
                    while chunk := response.read(65536):
                        total += len(chunk)
                        if total > pdf_io.MAX_INPUT_BYTES:
                            sizes.append(total)
                            raise TooLarge("Document exceeds MAX_INPUT_BYTES; discarded.")
                        if sum(sizes) + total > MAX_JOB_BYTES:
                            raise TooLarge("Job exceeds MAX_JOB_BYTES; document discarded.")
                        stream.write(chunk)
                    if response.length not in {None, 0}:
                        raise ProtocolError("Truncated NextDocument response.")
                    stream.flush()
                    os.fsync(stream.fileno())
                rename(temporary, name, staging, staging)
                sizes.append(total)
                names.append(name)
                fault_point("escl-after-fetch")
            finally:
                try:
                    os.unlink(temporary, dir_fd=staging)
                except FileNotFoundError:
                    pass


class TooLarge(CaptureError):
    pass


class DocumentCount(CaptureError):
    pass


def accept(staging, handover, names, evidence, mode, stop):
    reason = error = None
    result = data = None
    if evidence.jobs[-1].state != "Completed":
        reason = "job_not_completed"
    elif any(state in ADF_FAULTS or state not in ADF_SAFE for state in evidence.adf):
        reason = "adf_fault"
    elif len(names) != 1:
        reason = "document_count"
    else:
        fd = os.open(names[0], os.O_RDONLY | os.O_NOFOLLOW, dir_fd=staging)
        with os.fdopen(fd, "rb") as stream:
            data = stream.read(pdf_io.MAX_INPUT_BYTES + 1)
        try:
            # The runner checks between its steps, so a stop never cuts its cleanup short.
            result = worker_runner.inventory_snapshot_result(data, mode=mode, check=stop.check)
        except StopRequested:
            raise
        except IsolationError as exc:
            # Only a host that cannot isolate at all is infrastructure (outcome failed).
            # eSCL keeps every other code as a per-file quarantine and reports the code.
            # The consecutive timeout/resource failure breaker applies only to promote.
            if exc.code == "ISOLATION_UNAVAILABLE":
                raise
            reason, error = "inspect_failed", exc.code
        except CaptureError:
            reason, error = "inspect_failed", "CaptureError"
        if (
            result is not None
            and result.inventory.source.page_count != evidence.jobs[-1].images_completed
        ):
            reason = "image_count_mismatch"
    stop.check()
    if reason:
        return None, reason, error
    name = names[0]
    record = PromoteReceipt(
        id=new_id(),
        staging_name=name,
        staging_name_hex=os.fsencode(name).hex(),
        identity=identity_of(os.stat(name, dir_fd=staging, follow_symlinks=False)),
        sha256=sha256(data),
        size_bytes=len(data),
        page_count=result.inventory.source.page_count,
        state="promoting",
    )
    try:
        # The last check starts the hand-over: it is finished and reported as what it became.
        return handover.promote(record, stop.commit), None, None
    except StopRequested:
        raise
    except CaptureError:
        quarantined = handover.quarantine_file(
            name, record.identity, "handover_failed", record=record
        )
        return quarantined, quarantined.reason, None


def pull_job(
    client: Client,
    staging: int,
    handover: Handover,
    *,
    duplex: bool,
    resolution: int,
    color: str,
    poll_interval: float,
    mode,
    stop: StopRequest,
    region: ScanRegion = A4_REGION,
) -> EsclReport:
    settings = scan_settings(duplex, resolution, color, region=region)
    initial = client.status(stop.interruptible)
    stop.check()
    if initial.state != "Idle" or initial.adf_state != "ScannerAdfLoaded":
        return EsclReport(outcome="refused", reason="precheck", adf_states=(initial.adf_state,))
    job = client.create(settings, stop.interruptible)
    # From here to the DELETE a stop request is raised inside the ``try`` only (#84), and there
    # only while a call waits: a cleanup is never cut short.
    evidence = Evidence(client, job, poll_interval)
    evidence.adf.append(initial.adf_state)
    sizes: list[int] = []
    error = None
    reason = None
    downloaded = None
    deleted = False
    try:
        start_helper_thread(evidence.thread)
        downloaded = download(client, job, staging, sizes, stop.interruptible)
        evidence.finish(stop.interruptible)
    except (CaptureError, OSError) as exc:
        error = describe(exc)
        if isinstance(exc, TooLarge):
            reason = "too_large"
        elif isinstance(exc, DocumentCount):
            reason = "document_count"
        else:
            reason = "transport_error"
    finally:
        evidence.stop.set()
        # The DELETE is the last request of a job, unless a stop leaves no time for the poller.
        if evidence.thread.is_alive():
            with suppress(StopRequested):
                evidence.wait_for_poller(stop.interruptible)
        try:
            client.delete(job)
            deleted = True
        except (CaptureError, OSError) as exc:
            error = describe(exc)
            reason = reason or "transport_error"
        if evidence.thread.is_alive():
            evidence.thread.join()
    kept = "" if deleted else f" {JOB_MAY_REMAIN}"
    try:
        listed = sorted(name for name in list_directory(staging) if not name.startswith("."))
    except OSError as exc:
        if deleted:
            raise
        raise ProtocolError(f"{describe(exc)}{kept}") from exc
    names = listed
    if downloaded is not None:
        if sorted(downloaded) != listed or len(downloaded) != len(sizes):
            error = "Downloaded document names differ from staging entries or document count."
            reason = "transport_error"
        else:
            # Only this job's completed downloads may supply acceptance evidence.
            names = downloaded
    receipt = detail = None
    quarantined = []
    try:
        try:
            stop.check()
            if not reason and names:
                receipt, reason, detail = accept(staging, handover, names, evidence, mode, stop)
        except StopRequested:
            reason = "transport_error"
        error = detail if detail else error
        if reason == "handover_failed":
            quarantined.append(receipt)
            receipt = None
        elif reason:
            for name in names:
                identity = identity_of(os.stat(name, dir_fd=staging, follow_symlinks=False))
                quarantined.append(handover.quarantine_file(name, identity, reason))
    except IsolationError as exc:
        # The downloaded scan stays in STATE/downloads; the next run quarantines it as
        # `interrupted`. Nothing is handed over.
        reason, error = "inspect_unavailable", exc.code
    except (CaptureError, OSError) as exc:
        error = f"Document handover or quarantine failed: {describe(exc)}{kept}"
        raise ProtocolError(error) from exc
    if kept:
        error = f"{error}{kept}"
    final = evidence.jobs[-1] if evidence.jobs else None
    if reason in {"transport_error", "inspect_unavailable"}:
        outcome = "failed"
    elif reason:
        outcome = "quarantined"
    elif receipt:
        outcome = receipt.state
    else:
        outcome = "no_document"
    return EsclReport(
        outcome=outcome,
        job_url=client.origin + job,
        job_state=final.state if final else None,
        images_completed=final.images_completed if final else None,
        adf_states=tuple(evidence.adf),
        job_observations=tuple(evidence.jobs),
        document_count=len(sizes),
        document_sizes=tuple(sizes),
        reason=reason,
        error=error,
        receipt=receipt,
        quarantine_receipts=tuple(quarantined),
    )


def stopped(report: EsclReport, stop: StopRequest) -> EsclReport:
    """``report``, or the failure that a stop makes of it when no hand-over had started.

    The host that installs the signal handler calls this once more after it has removed the
    handler, so that a signal which arrives while the report is built is named as well.
    """
    if stop.message is None or stop.committed or report.reason == "lock_held":
        return report
    unavailable = report.reason == "inspect_unavailable"
    return report.model_copy(
        update={
            "outcome": "failed",
            "reason": report.reason if unavailable else "transport_error",
            "error": stop.explain(report.error),
        }
    )


def escl_pull(
    device_url: str,
    spool: Path,
    state: Path,
    *,
    pin: str,
    duplex: bool = False,
    resolution: int = 300,
    color: str = "grayscale",
    timeout: float = 10,
    document_timeout: float = 300,
    poll_interval: float = 1,
    max_attempts: int = 4,
    mode: limits.IsolationMode | None = None,
    region: ScanRegion = A4_REGION,
    stop: StopRequest | None = None,
) -> EsclReport:
    stop = StopRequest() if stop is None else stop
    if not math.isfinite(poll_interval) or poll_interval <= 0:
        raise CaptureError("Poll interval must be finite and positive.")
    # Validate the whole request body before any lock, directory, or device contact (#131).
    scan_settings(duplex, resolution, color, region=region)
    client = Client(
        device_url,
        pin,
        timeout=timeout,
        document_timeout=document_timeout,
        max_attempts=max_attempts,
    )
    report = None
    try:
        with layout(spool, state) as (staging, handover, recovered):
            try:
                report = pull_job(
                    client,
                    staging,
                    handover,
                    duplex=duplex,
                    resolution=resolution,
                    color=color,
                    poll_interval=poll_interval,
                    mode=limits.DEFAULT_MODE if mode is None else mode,
                    region=region,
                    stop=stop,
                )
            except ProtocolError as exc:
                error = stop.explain(str(exc))
                report = EsclReport(outcome="failed", reason="transport_error", error=error)
            report = report.model_copy(update={"recovered": tuple(recovered)})
    except (CaptureError, OSError) as exc:
        # Closing the state failed after the job: its report is lost, a job left behind is not.
        if report is None or JOB_MAY_REMAIN not in (report.error or ""):
            raise
        raise ProtocolError(f"{describe(exc)} {JOB_MAY_REMAIN}") from exc
    return stopped(report, stop)


def escl_pull_report(*args, stop: StopRequest | None = None, **kwargs) -> EsclReport:
    """Run escl_pull; configuration, lock, and OS errors become a ``failed`` report."""
    stop = StopRequest() if stop is None else stop
    try:
        return escl_pull(*args, stop=stop, **kwargs)
    except (CaptureError, OSError, ValueError) as exc:
        locked = str(exc) == LOCK_MESSAGE
        return EsclReport(
            outcome="failed",
            error=describe(exc) if locked else stop.explain(describe(exc)),
            reason=(
                "lock_held"
                if locked
                else "transport_error"
                if isinstance(exc, ProtocolError) or stop.message is not None
                else "configuration_error"
            ),
        )


def report_exit_code(report: EsclReport) -> int:
    """The ``iceshelf-capture escl-pull`` exit code for a report."""
    return LOCK_EXIT_CODE if report.reason == "lock_held" else EXIT_CODES[report.outcome]
