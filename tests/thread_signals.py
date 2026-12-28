"""Per-thread signal state of a child process, for the stop-signal tests (#210, #216)."""

import ctypes
import errno
import os
import signal
import time
from pathlib import Path

STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT)
STOP_BITS = sum(1 << (signum - 1) for signum in STOP_SIGNALS)
LIBC = ctypes.CDLL(None, use_errno=True)


def thread_status(pid):
    """The /proc status fields of each thread of ``pid``; threads that ended are left out."""
    found = {}
    for name in os.listdir(f"/proc/{pid}/task"):
        try:
            text = Path(f"/proc/{pid}/task/{name}/status").read_text()
        except (FileNotFoundError, ProcessLookupError):
            continue
        fields = dict(line.split(":\t", 1) for line in text.splitlines() if ":\t" in line)
        # A thread that the kernel is releasing can still be read once: it reports no threads and
        # empty signal sets, whatever it blocked or had pending.
        if int(fields["Threads"]):
            found[int(name)] = fields
    return found


def still_running(pid, tids, timeout=10):
    """Those of ``tids`` that have not ended within ``timeout`` seconds."""
    deadline = time.monotonic() + timeout
    while (left := set(tids) & set(thread_status(pid))) and time.monotonic() < deadline:
        time.sleep(0.01)
    return left


def tgkill(pid, tid, signum):
    """Send ``signum`` to one thread (glibc's wrapper, no syscall number); False if it ended."""
    if LIBC.tgkill(pid, tid, signum) == 0:
        return True
    if ctypes.get_errno() == errno.ESRCH:
        return False
    raise OSError(ctypes.get_errno(), "tgkill failed")
