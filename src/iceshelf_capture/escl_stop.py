"""One stop request for a running eSCL job: recorded by a signal handler, raised at safe points."""

import signal
from collections.abc import Iterator
from contextlib import contextmanager

from iceshelf_capture.escl_protocol import ProtocolError


class StopRequested(ProtocolError):
    """The job was asked to stop; the message names the signal."""


class StopRequest:
    """The state between a signal handler and the job it stops.

    ``receive`` only records the signal, so it can arrive between any two steps without skipping
    the job's DELETE. Only the calls that wait for the device or another thread run inside
    ``interruptible`` and end at once, so no cleanup is ever cut short; everything else calls
    ``check`` where the job can still be accounted for. ``commit`` is the last check: a signal
    after it no longer changes the result.
    """

    def __init__(self) -> None:
        self.message: str | None = None
        self.committed = False
        self._interrupt = False

    def receive(self, number: int, _frame: object) -> None:
        """The signal handler. Only the first signal counts; it raises at most once."""
        if self.message is None:
            self.message = f"Job interrupted by {signal.Signals(number).name}."
        if self._interrupt:
            self._interrupt = False
            self.check()

    def check(self) -> None:
        if self.message is not None:
            raise StopRequested(self.message)

    def commit(self) -> None:
        """Start what a stop must not leave half done, unless a stop arrived before."""
        self.check()
        self.committed = True

    @contextmanager
    def interruptible(self) -> Iterator[None]:
        """Raise for a signal received before or during the block, never after it."""
        self._interrupt = True
        try:
            self.check()
            yield
        finally:
            self._interrupt = False

    def explain(self, error: str | None) -> str | None:
        """``error`` as report text, led by the stop request unless it names it already."""
        if self.message is None or (error is not None and self.message in error):
            return error
        return self.message if error is None else f"{self.message} {error}"
