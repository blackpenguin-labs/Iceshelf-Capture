"""Fail-closed scanner staging reconciler: observed close, quiet time, isolated inspection."""

import errno
import math
import os
import stat
import threading
import time
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path

from iceshelf_capture import inotify_linux, limits, worker_runner
from iceshelf_capture.errors import CaptureError, IsolationError
from iceshelf_capture.intake_snapshot import identity_of
from iceshelf_capture.intake_spool import display_name
from iceshelf_capture.intake_store import exclusive_lock, fsync_directory
from iceshelf_capture.models_intake import is_in_progress_name, is_valid_utf8_name
from iceshelf_capture.models_promote import PromoteReceipt, PromoteReport
from iceshelf_capture.pdf_io import MAX_INPUT_BYTES
from iceshelf_capture.promote_move import (
    DIR_FLAGS,
    READ_FLAGS,
    Handover,
    exists,
    list_directory,
    new_id,
)
from iceshelf_capture.promote_state import Candidate, CompletionState
from iceshelf_capture.publication import sha256


def resolve_roots(staging: Path, spool: Path, state: Path) -> tuple[Path, Path, Path]:
    try:
        roots = tuple(path.resolve(strict=True) for path in (staging, spool, state))
        if not all(path.is_dir() for path in roots):
            raise OSError
    except (OSError, RuntimeError):
        raise CaptureError("Staging, spool, and state must be existing directories.") from None
    for i, left in enumerate(roots):
        for right in roots[i + 1 :]:
            if left == right or left in right.parents or right in left.parents:
                raise CaptureError("Promotion directories must be distinct and not nested.")
    if len({p.stat().st_dev for p in roots}) != 1:
        raise CaptureError("Promotion directories must be on the same filesystem.")
    return roots


class PromotionBreakerTripped(CaptureError):
    """Stop promotion while preserving the completed work in the final round."""

    def __init__(self, report: PromoteReport, limit: int):
        super().__init__(
            f"Promotion stopped: consecutive inspection failure limit {limit} reached."
        )
        self.report = report


class Promoter:
    """Hold descriptors, the state lock, and a mandatory inotify watch for the whole session."""

    def __init__(
        self,
        staging: Path,
        spool: Path,
        state: Path,
        *,
        quiet: float = 30.0,
        mode: limits.IsolationMode | None = None,
        recover: bool = True,
        max_consecutive_failures: int = 3,
    ):
        if type(max_consecutive_failures) is not int or max_consecutive_failures < 1:
            raise CaptureError("The consecutive failure limit must be a positive integer.")
        self.max_consecutive_failures = max_consecutive_failures
        self.consecutive_failures = 0
        if not math.isfinite(quiet) or quiet < 0:
            raise CaptureError("The quiet period must be finite and non-negative.")
        self.roots = resolve_roots(staging, spool, state)
        self.quiet, self.mode = quiet, mode
        self.recover_on_start = recover
        self.completion = CompletionState()
        self.stack = ExitStack()
        self.own_moves: set[tuple[int, str, int]] = set()
        self.startup_names: set[str] = set()
        self.departed: dict[str, Candidate] = {}
        self.overflows = 0
        self.namespace_changes = 0
        self.rescan_pending = False

    def __enter__(self):
        try:
            staging, spool, state = self.roots
            self.stack.enter_context(
                exclusive_lock(state / "lock", "Another promoter holds this state.")
            )
            descriptors = []
            for path in self.roots:
                descriptor = os.open(path, DIR_FLAGS)
                self.stack.callback(os.close, descriptor)
                descriptors.append(descriptor)
            self.staging, self.spool, self.state = descriptors
            children = []
            for name in ("receipts", "quarantine"):
                try:
                    os.mkdir(name, 0o700, dir_fd=self.state)
                except FileExistsError:
                    pass
                descriptor = os.open(name, DIR_FLAGS, dir_fd=self.state)
                self.stack.callback(os.close, descriptor)
                if os.fstat(descriptor).st_dev != os.fstat(self.staging).st_dev:
                    raise CaptureError("Promotion state must be on the staging filesystem.")
                children.append(descriptor)
            fsync_directory(self.state)
            # /proc pins the watch to the held directory rather than a replaceable root path.
            self.reader = inotify_linux.open_event_reader(f"/proc/self/fd/{self.staging}/.")
            self.stack.callback(self.reader.close)
            self.handover = Handover(
                self.staging,
                self.spool,
                *children,
                before_move=self.events,
                after_move=self._moved,
                restore=self._restore,
            )
            self.recovered = self.handover.recover() if self.recover_on_start else []
            # No startup file can acquire completion evidence from a queued close.
            self.startup_names = set(list_directory(self.staging))
            return self
        except inotify_linux.InotifyUnavailable:
            self.stack.close()
            raise CaptureError("Promotion requires working inotify; polling is unsafe.") from None
        except OSError:
            self.stack.close()
            raise CaptureError("Cannot open the promotion directory layout safely.") from None
        except BaseException:
            self.stack.close()
            raise

    def __exit__(self, *exc_info):
        self.stack.close()

    def _moved(self, src: str, dst: str, source: int, target: int, cookie: int) -> None:
        if source == self.staging:
            self.own_moves.add((inotify_linux.IN_MOVED_FROM, src, cookie))
            candidate = self.completion.files.pop(src, None)
            if candidate is None:
                self.departed.pop(src, None)
            else:
                self.departed[src] = candidate
        if target == self.staging:
            self.own_moves.add((inotify_linux.IN_MOVED_TO, dst, cookie))

    def _restore(self, name: str, target: str, moved: tuple) -> bool:
        candidate = self.departed.pop(name, None)
        if exists(self.staging, name):
            return False
        overflows = self.overflows
        # Producer arrivals queued after before_move still describe the departed
        # inode. Drain them against its private location, never invent a close
        # from our own rollback's MOVED_TO.
        self.events((name, moved))
        candidate = self.completion.files.pop(name, candidate)
        try:
            self.handover._rename(target, name, self.handover.quarantine, self.staging)
        except CaptureError:
            if exists(self.handover.quarantine, target):
                return False
            raise
        self.events()
        current = identity_of(os.stat(name, dir_fd=self.staging, follow_symlinks=False))
        if (
            name not in self.startup_names
            and not self.completion.is_unobserved(current)
            and self.overflows == overflows
            and candidate is not None
            and candidate.state == "closed"
            and candidate.identity is not None
            and candidate.identity[:4] == moved[:4]
            and current[:4] == moved[:4]
            and name not in self.completion.files
        ):
            self.completion.files[name] = Candidate("closed", time.monotonic(), current)
        return True

    def _own_event(self, mask: int, name: str, cookie: int) -> bool:
        for expected in (inotify_linux.IN_MOVED_FROM, inotify_linux.IN_MOVED_TO):
            token = (expected, name, cookie)
            if mask & expected and token in self.own_moves:
                self.own_moves.remove(token)
                return True
        return False

    def events(self, departed: tuple[str, tuple] | None = None) -> None:
        self._event_batch(departed)
        for _ in range(3):
            if not self.rescan_pending:
                break
            namespace_changes = self.namespace_changes
            missing = False
            for entry in list_directory(self.staging):
                try:
                    info = os.stat(entry, dir_fd=self.staging, follow_symlinks=False)
                except FileNotFoundError:
                    missing = True
                    continue
                self.completion.require_unobserved(identity_of(info))
            self._event_batch(departed)
            # A quiet list/stat pass proves that no renamed occurrence was missed.
            if not missing and self.namespace_changes == namespace_changes:
                self.rescan_pending = False

    def _event_batch(self, departed: tuple[str, tuple] | None) -> None:
        try:
            events = self.reader.events_with_cookies()
        except inotify_linux.InotifyUnavailable:
            raise CaptureError("Promotion lost its inotify watch; refusing to continue.") from None
        for mask, name, cookie in events:
            if mask & (
                inotify_linux.IN_CREATE
                | inotify_linux.IN_DELETE
                | inotify_linux.IN_MOVED_FROM
                | inotify_linux.IN_MOVED_TO
                | inotify_linux.IN_Q_OVERFLOW
            ):
                self.namespace_changes += 1
            if mask & inotify_linux.IN_Q_OVERFLOW:
                self.overflows += 1
                self.rescan_pending = True
                if departed is not None:
                    self.completion.require_unobserved(departed[1])
            if name and is_in_progress_name(name):
                continue
            identity = None
            if name:
                try:
                    identity = identity_of(
                        os.stat(name, dir_fd=self.staging, follow_symlinks=False)
                    )
                except FileNotFoundError:
                    if departed is not None and name == departed[0]:
                        identity = departed[1]
            if self._own_event(mask, name, cookie):
                continue
            self.completion.event(mask, name, time.monotonic(), identity)
        # The reader drains the queue completely; unmatched tokens cannot be reused
        # against a future producer rename (for example after an overflow).
        self.own_moves.clear()

    def round(self) -> PromoteReport:
        self.events()
        promoted = [r for r in self.recovered if r.state == "promoted"]
        quarantined = [r for r in self.recovered if r.state == "quarantined"]
        self.recovered = []
        blocked, waiting = [], []

        def report() -> PromoteReport:
            self.startup_names.clear()
            withdrawn, self.completion.withdrawn = self.completion.withdrawn, 0
            return PromoteReport(
                promoted=tuple(promoted),
                quarantined=tuple(quarantined),
                blocked=tuple(blocked),
                waiting=tuple(waiting),
                withdrawn=withdrawn,
            )

        namespace_changes = self.namespace_changes
        names = sorted(list_directory(self.staging), key=os.fsencode)
        if self.completion.unobserved:
            present = []
            missing = False
            for name in names:
                try:
                    info = os.stat(name, dir_fd=self.staging, follow_symlinks=False)
                except FileNotFoundError:
                    missing = True
                    continue
                present.append(identity_of(info))
            self.events()
            # Only a quiet namespace scan proves that an uncertain inode has left.
            if not missing and self.namespace_changes == namespace_changes:
                self.completion.retain_unobserved(present)
        for name in names:
            if is_in_progress_name(name):
                continue
            self.events()
            try:
                info = os.stat(name, dir_fd=self.staging, follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode):
                    blocked.append(display_name(name))
                    self.completion.files.pop(name, None)
                    continue
                identity = identity_of(info)
                candidate = self.completion.files.get(name)
                reason = None
                error_code = None
                if (
                    name in self.startup_names
                    or self.completion.is_unobserved(identity)
                    or candidate is None
                    or candidate.state == "unobserved"
                ):
                    reason = "unobserved_close"
                elif (
                    candidate.state == "writing" or time.monotonic() - candidate.since < self.quiet
                ):
                    waiting.append(display_name(name))
                    continue
                elif candidate.identity != identity:
                    reason = "unstable"
                elif not is_valid_utf8_name(name) or name == "intake.json":
                    reason = "invalid_name"
                elif info.st_mtime_ns > time.time_ns() + 1_000_000_000:
                    reason = "future_mtime"
                elif info.st_size == 0:
                    reason = "empty"
                elif info.st_size > MAX_INPUT_BYTES:
                    reason = "too_large"
                if reason is None:
                    if self.rescan_pending:
                        waiting.append(display_name(name))
                        continue
                    data = self._snapshot(name, identity)
                    if data is None:
                        reason = "unstable"
                    else:
                        try:
                            result = worker_runner.inventory_snapshot_result(
                                data, mode=limits.DEFAULT_MODE if self.mode is None else self.mode
                            )
                        except IsolationError as exc:
                            if exc.code not in {
                                "INPUT_REJECTED",
                                "WORKER_TIMEOUT",
                                "RESOURCE_LIMIT",
                            }:
                                raise
                            if exc.code != "INPUT_REJECTED":
                                error_code = exc.code
                            reason = "inspect_failed"
                        except CaptureError:
                            reason = "inspect_failed"
                if reason is not None:
                    receipt = self.handover.quarantine_file(
                        name, identity, reason, error_code=error_code
                    )
                    self.departed.pop(name, None)
                    if receipt is not None:
                        quarantined.append(receipt)
                        if receipt.error_code in {"WORKER_TIMEOUT", "RESOURCE_LIMIT"}:
                            self.consecutive_failures += 1
                            if self.consecutive_failures >= self.max_consecutive_failures:
                                raise PromotionBreakerTripped(
                                    report(), self.max_consecutive_failures
                                )
                        if receipt.reason == "unobserved_close":
                            self.completion.handled_unobserved(receipt.identity)
                    else:
                        waiting.append(display_name(name))
                    continue
                # Events during inspection invalidate the elapsed quiet period, even when
                # the producer happened to restore the old size/mtime.
                self.events()
                if self.rescan_pending or self.completion.files.get(name) != candidate:
                    waiting.append(display_name(name))
                    continue
                if (
                    identity_of(os.stat(name, dir_fd=self.staging, follow_symlinks=False))
                    != identity
                ):
                    receipt = self.handover.quarantine_file(name, identity, "unstable")
                    self.departed.pop(name, None)
                    if receipt is not None:
                        quarantined.append(receipt)
                    else:
                        waiting.append(display_name(name))
                    continue
                record = PromoteReceipt(
                    id=new_id(),
                    staging_name=name,
                    staging_name_hex=os.fsencode(name).hex(),
                    identity=identity,
                    sha256=sha256(data),
                    size_bytes=len(data),
                    page_count=result.inventory.source.page_count,
                    state="promoting",
                )
                self.completion.files.pop(name, None)
                receipt = self.handover.promote(record)
                self.departed.pop(name, None)
                (promoted if receipt.state == "promoted" else quarantined).append(receipt)
                if receipt.state == "promoted":
                    self.consecutive_failures = 0
            except FileNotFoundError:
                self.completion.files.pop(name, None)
                self.completion.withdrawn += 1
        return report()

    def _snapshot(self, name: str, identity) -> bytes | None:
        try:
            descriptor = os.open(name, READ_FLAGS, dir_fd=self.staging)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                return None
            raise
        try:
            if identity_of(os.fstat(descriptor)) != identity:
                return None
            chunks, total = [], 0
            while chunk := os.read(descriptor, 1024 * 1024):
                total += len(chunk)
                if total > identity[2]:
                    return None
                chunks.append(chunk)
            if total != identity[2] or identity_of(os.fstat(descriptor)) != identity:
                return None
            return b"".join(chunks)
        finally:
            os.close(descriptor)


def promote(
    staging: Path,
    spool: Path,
    state: Path,
    *,
    quiet: float = 30.0,
    interval: float = 60.0,
    once: bool = False,
    stop: threading.Event | None = None,
    on_report: Callable[[PromoteReport], None] | None = None,
    mode: limits.IsolationMode | None = None,
    max_consecutive_failures: int = 3,
) -> None:
    if not math.isfinite(interval) or interval <= 0:
        raise CaptureError("The interval must be finite and positive.")
    stop = threading.Event() if stop is None else stop
    with Promoter(
        staging,
        spool,
        state,
        quiet=quiet,
        mode=mode,
        max_consecutive_failures=max_consecutive_failures,
    ) as promoter:
        while True:
            try:
                report = promoter.round()
            except PromotionBreakerTripped as exc:
                if on_report is not None:
                    on_report(exc.report)
                raise
            if on_report is not None:
                on_report(report)
            if once or stop.is_set():
                return
            delay = promoter.completion.delay(time.monotonic(), quiet, interval)
            deadline = time.monotonic() + delay
            while not stop.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0 or promoter.reader.wait(min(remaining, 0.2)):
                    break
            if stop.is_set():
                return
