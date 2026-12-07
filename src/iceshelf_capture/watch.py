"""Long-running intake loop: inotify wake-ups plus periodic full reconciliation rounds."""

import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

from iceshelf_capture import inotify_linux
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.ingest import ingest_once
from iceshelf_capture.inotify_linux import InotifyUnavailable, Notifier
from iceshelf_capture.intake_store import resolve_roots
from iceshelf_capture.models_intake import IngestReport

DEBOUNCE_SECONDS = 0.5
_SLICE_SECONDS = 0.2
# Reasons that resolve with time alone, without any directory event.
_TIMED = {"settling", "unstable", "vanished"}


def _warn(interval: float) -> None:
    sys.stderr.write(
        f"Warning: inotify is unavailable for this spool; polling every {interval:g} s.\n"
    )
    sys.stderr.flush()


def watch(
    spool: Path,
    store: Path,
    *,
    interval: float = 60.0,
    min_age: float = 5.0,
    stop: threading.Event | None = None,
    on_report: Callable[[IngestReport], None] | None = None,
    debounce: float = DEBOUNCE_SECONDS,
    group_read: bool = False,
) -> None:
    """Run rounds until ``stop`` is set. Events only wake the loop; each round reconciles fully.

    A round always runs at least every ``interval`` seconds. The current round is finished
    before stopping.
    """
    if not interval > 0:
        raise CaptureError("The interval must be a positive number of seconds.")
    stop = threading.Event() if stop is None else stop
    spool_path, _ = resolve_roots(spool, store)
    notifier = _open(spool_path, interval)
    try:
        while True:
            report = ingest_once(spool, store, min_age=min_age, group_read=group_read)
            if on_report is not None:
                on_report(report)
            if stop.is_set():
                return
            delay = interval
            if any(item.reason in _TIMED for item in report.waiting):
                delay = min(interval, max(1.0, min_age))
            woken = False
            if notifier is not None:
                try:
                    names = {item.source for item in report.waiting}
                    woken = notifier.sync_batches(names)
                except InotifyUnavailable:
                    notifier = _degrade(notifier, interval)
            if not _sleep(stop, notifier, delay, debounce, woken):
                return
    finally:
        if notifier is not None:
            notifier.close()


def _open(spool: Path, interval: float) -> Notifier | None:
    try:
        return inotify_linux.open_notifier(spool)
    except InotifyUnavailable:
        _warn(interval)
        return None


def _degrade(notifier: Notifier, interval: float) -> None:
    notifier.close()
    _warn(interval)


def _sleep(
    stop: threading.Event,
    notifier: Notifier | None,
    delay: float,
    debounce: float,
    woken: bool,
) -> bool:
    """Wait for an event, the delay, or stop. False means stop was requested."""
    deadline = time.monotonic() + delay
    while not stop.is_set():
        remaining = deadline - time.monotonic()
        if remaining <= 0 and not woken:
            return True
        if notifier is None:
            stop.wait(remaining)
            continue
        if woken or notifier.wait(min(remaining, _SLICE_SECONDS)):
            stop.wait(debounce)
            notifier.drain()
            return not stop.is_set()
    return False
