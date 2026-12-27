"""File queue in front of ``escl_pull``: requests in, one durable result per request out.

The result file is the commit point. Before a scan starts, a ``running`` marker is written to
the state directory; a restart finds a marker without a result and records ``interrupted``
instead of scanning again, because a repeated scan could consume new paper and hand over
another document that nobody requested.
"""

import json
import os
import stat
import sys
import threading
from collections.abc import Callable
from pathlib import Path

from pydantic import ValidationError

from iceshelf_capture.errors import CaptureError
from iceshelf_capture.escl_pull import escl_pull_report, report_exit_code
from iceshelf_capture.escl_queue_models import (
    SAFE_ID,
    Device,
    DeviceConfig,
    QueueResult,
    ScanRequest,
    check_allowed,
    describe,
    load_device_config,
    make_result,
    read_bounded,
)
from iceshelf_capture.intake_spool import list_directory
from iceshelf_capture.intake_store import exclusive_lock, fsync_directory
from iceshelf_capture.promote_move import DIR_FLAGS, new_id, rename
from iceshelf_capture.publication import canonical_json, write_new_json

QUEUE_LOCK_MESSAGE = "Another escl-queue holds this state."
MARKERS = "queue-running"
DONE = "done"


def _dir(path: Path, label: str) -> Path:
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError):
        raise CaptureError(f"The {label} must be an existing directory.") from None
    if not resolved.is_dir():
        raise CaptureError(f"The {label} must be an existing directory.")
    return resolved


def _entry(directory: Path, name: str) -> str:
    """``absent``, ``result`` (a regular file), or ``blocked`` (anything else at that name)."""
    try:
        info = os.stat(directory / name, follow_symlinks=False)
    except FileNotFoundError:
        return "absent"
    return "result" if stat.S_ISREG(info.st_mode) else "blocked"


def _exists(directory: Path, name: str) -> bool:
    return _entry(directory, name) == "result"


def _fsync_dir(path: Path) -> None:
    descriptor = os.open(path, DIR_FLAGS)
    try:
        fsync_directory(descriptor)
    finally:
        os.close(descriptor)


class Queue:
    def __init__(
        self,
        requests: Path,
        results: Path,
        spool: Path,
        state: Path,
        config: DeviceConfig,
        pull_options: dict,
        on_result: Callable[[QueueResult], None],
        stop: threading.Event,
    ):
        self.requests, self.results, self.spool, self.state = requests, results, spool, state
        self.config, self.pull_options = config, pull_options
        self.on_result, self.stop = on_result, stop
        self.markers = state / MARKERS
        self.warned: set[str] = set()

    # -- result and marker files ------------------------------------------------------------

    def publish(self, result: QueueResult) -> bool:
        """Exclusive publication; an existing result is never replaced.

        True when a regular result file holds the name afterwards. Only then may the caller
        archive the request or clear its running marker: with a non-file entry at the name the
        requester has no answer yet.
        """
        name = f"{result.request_id}.json"
        try:
            # Group-readable (0640): the requester reads results through a shared group.
            write_new_json(
                self.results / name,
                result.model_dump(mode="json"),
                mode=0o640,
            )
        except FileExistsError:
            if self.answered(name):
                return True
            self.warn_blocked(name)
            return False
        _fsync_dir(self.results)
        self.on_result(result)
        return True

    def answered(self, name: str) -> bool:
        """True when a result file holds the name, durably.

        An earlier process may have died between the link and the directory sync. Without the
        sync a power loss could take the result after the marker or the request was removed.
        """
        if not _exists(self.results, name):
            return False
        _fsync_dir(self.results)
        return True

    def warn_blocked(self, name: str) -> None:
        if name not in self.warned:
            self.warned.add(name)
            sys.stderr.write("Warning: a non-file entry blocks a result name.\n")

    def mark_running(self, request: ScanRequest) -> None:
        """Durable before the scan starts: a lost marker would let a restart scan again."""
        try:
            self.markers.mkdir(mode=0o700)
        except FileExistsError:
            pass
        else:
            _fsync_dir(self.state)
        write_new_json(
            self.markers / f"{request.request_id}.json",
            {"request_id": request.request_id, "device": request.device},
        )
        _fsync_dir(self.markers)

    def clear_marker(self, request_id: str) -> None:
        (self.markers / f"{request_id}.json").unlink(missing_ok=True)
        if self.markers.is_dir():
            descriptor = os.open(self.markers, DIR_FLAGS)
            try:
                fsync_directory(descriptor)
            finally:
                os.close(descriptor)

    def recover_markers(self) -> None:
        """A marker without a result means the scan outcome is unknown: record, never re-run."""
        if not self.markers.is_dir():
            return
        for name in sorted(os.listdir(self.markers)):
            stem = name.removesuffix(".json")
            if name.startswith(".") or stem == name or not SAFE_ID.fullmatch(stem):
                continue
            if not self.answered(name):
                try:
                    device = json.loads(read_bounded(self.markers / name)).get("device")
                except (CaptureError, ValueError, AttributeError):
                    device = None
                published = self.publish(
                    make_result(
                        stem,
                        device if isinstance(device, str) else None,
                        "failed",
                        code="interrupted",
                        message=(
                            "escl-queue stopped after the scan started and before its result "
                            "was recorded; the scan outcome is unknown and it was not repeated. "
                            "Check the spool and STATE/quarantine, then submit a new request."
                        ),
                    )
                )
                if not published:
                    continue  # the marker keeps blocking the request until it has an answer
            self.clear_marker(stem)

    # -- request files ------------------------------------------------------------------------

    def archive(self, request_fd: int, name: str) -> None:
        """Move a handled request to ``done/`` without replacing anything there."""
        created = True
        try:
            os.mkdir(DONE, 0o750, dir_fd=request_fd)
        except FileExistsError:
            created = False
        done_fd = os.open(DONE, DIR_FLAGS, dir_fd=request_fd)
        try:
            if created:
                os.fchmod(done_fd, 0o750)  # umask-proof, on the opened directory itself
            try:
                rename(name, name, request_fd, done_fd)
            except CaptureError:
                # The same id was handled before; keep both files.
                rename(name, f"{name.removesuffix('.json')}.{new_id()}.json", request_fd, done_fd)
        finally:
            os.close(done_fd)

    def load(self, request_fd: int, name: str) -> ScanRequest | tuple[str, str | None]:
        """Return the request, or ``(message, claimed_device)`` when it is invalid."""
        stem = name.removesuffix(".json")
        try:
            data = read_bounded(name, dir_fd=request_fd)
            request = ScanRequest.model_validate_json(data)
        except CaptureError as exc:
            return str(exc), None
        except ValidationError as exc:
            return f"Invalid request: {describe(exc)}", None
        if request.request_id != stem:
            return "request_id must equal the file name stem", request.device
        return request

    def pending(self, request_fd: int) -> list[str]:
        names = []
        for name in sorted(list_directory(request_fd)):
            stem = name.removesuffix(".json")
            if name.startswith(".") or stem == name or name == DONE:
                continue
            if not SAFE_ID.fullmatch(stem):
                if name not in self.warned:
                    self.warned.add(name)
                    sys.stderr.write("Warning: ignoring request file with an unsafe name.\n")
                continue
            names.append(name)
        return names

    # -- processing ---------------------------------------------------------------------------

    def run_pass(self, request_fd: int) -> None:
        self.recover_markers()
        valid: list[tuple[ScanRequest, str]] = []
        for name in self.pending(request_fd):
            stem = name.removesuffix(".json")
            entry = _entry(self.results, name)
            if entry == "result" and self.answered(name):
                self.archive(request_fd, name)  # result is the commit point: never re-run
                continue
            if entry == "blocked":
                # Something that is not a result file holds the name: no result can be
                # published, so the request waits (never runs) until an operator clears it.
                self.warn_blocked(name)
                continue
            if _exists(self.markers, name):
                # The scan started before and its answer was blocked when recovery looked. Only
                # recovery may answer it, on the next pass; it is never scanned again.
                continue
            loaded = self.load(request_fd, name)
            if isinstance(loaded, ScanRequest):
                valid.append((loaded, name))
            else:
                message, device = loaded
                self.reject(request_fd, name, stem, device, message)
        valid.sort(key=lambda item: (item[0].created_at, item[1]))
        for request, name in valid:
            if self.stop.is_set():
                return
            self.execute(request_fd, request, name)

    def reject(self, request_fd, name, request_id, device, message) -> None:
        if self.publish(
            make_result(
                request_id, device, "request_invalid", code="request_invalid", message=message
            )
        ):
            self.archive(request_fd, name)

    def execute(self, request_fd: int, request: ScanRequest, name: str) -> None:
        device: Device | None = self.config.devices.get(request.device)
        if device is None:
            return self.reject(
                request_fd, name, request.request_id, request.device, "unknown device alias"
            )
        problem = check_allowed(request, device)
        if problem:
            return self.reject(request_fd, name, request.request_id, request.device, problem)
        self.mark_running(request)
        report = escl_pull_report(
            device.url,
            self.spool,
            self.state,
            pin=device.pin,
            duplex=request.options.duplex,
            resolution=request.options.resolution,
            color=request.options.color,
            region=device.scan_region(),
            **self.pull_options,
        )
        if report.reason == "lock_held":
            # A plain escl-pull holds STATE/lock: nothing was scanned. Keep the request for
            # the next pass instead of consuming it with a failure.
            self.clear_marker(request.request_id)
            return None
        if self.publish(
            make_result(
                request.request_id,
                request.device,
                report.outcome,
                exit_code=report_exit_code(report),
                report=report,
            )
        ):
            self.archive(request_fd, name)
            self.clear_marker(request.request_id)
        # Otherwise the marker stays: once the name is free, recovery answers `interrupted`
        # and the scan is never repeated.


def run_queue(
    requests: Path,
    results: Path,
    spool: Path,
    state: Path,
    device_config: Path,
    *,
    once: bool = False,
    interval: float = 2.0,
    stop: threading.Event | None = None,
    on_result: Callable[[QueueResult], None] = lambda result: None,
    pull_options: dict | None = None,
) -> None:
    """Process requests oldest first, one at a time, until ``stop`` (or after one pass)."""
    if not interval > 0 or interval == float("inf"):
        raise CaptureError("The interval must be a finite positive number of seconds.")
    stop = threading.Event() if stop is None else stop
    config = load_device_config(device_config)
    paths = [
        _dir(path, label)
        for path, label in (
            (requests, "requests directory"),
            (results, "results directory"),
            (spool, "spool"),
            (state, "state directory"),
        )
    ]
    if len(set(paths)) != 4:
        raise CaptureError("Requests, results, spool, and state must be distinct directories.")
    if not os.access(paths[1], os.W_OK | os.X_OK):
        raise CaptureError("The results directory must be writable.")
    queue = Queue(*paths, config, dict(pull_options or {}), on_result, stop)
    with exclusive_lock(paths[3] / "queue-lock", QUEUE_LOCK_MESSAGE):
        request_fd = os.open(paths[0], DIR_FLAGS)
        try:
            while True:
                queue.run_pass(request_fd)
                if once or stop.is_set() or stop.wait(interval):
                    return
        finally:
            os.close(request_fd)


def result_line(result: QueueResult) -> str:
    return canonical_json(result.model_dump(mode="json")).decode("utf-8")
