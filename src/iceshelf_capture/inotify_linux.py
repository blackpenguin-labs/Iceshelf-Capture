"""Minimal inotify wake-up source over ctypes (no dependency). Events only wake the loop.

Every reconciliation round re-lists the spool, so event contents are never interpreted; a queue
overflow or an unknown event is as good as any other. Any setup problem raises
InotifyUnavailable and the caller falls back to polling.
"""

import ctypes
import errno
import os
import select
import struct
import sys
from pathlib import Path

IN_MODIFY = 0x00000002
IN_ATTRIB = 0x00000004
IN_Q_OVERFLOW = 0x00004000
IN_IGNORED = 0x00008000
IN_DELETE_SELF = 0x00000400
IN_MOVE_SELF = 0x00000800
IN_CLOSE_WRITE = 0x00000008
IN_MOVED_FROM = 0x00000040
IN_MOVED_TO = 0x00000080
IN_CREATE = 0x00000100
IN_DELETE = 0x00000200
IN_ONLYDIR = 0x01000000
IN_DONT_FOLLOW = 0x02000000
MASK = IN_CLOSE_WRITE | IN_MOVED_TO | IN_CREATE | IN_DELETE | IN_MOVED_FROM
_READ_BYTES = 64 * 1024


class InotifyUnavailable(Exception):
    """inotify cannot be used here (platform, filesystem, or watch limit)."""


class Notifier:
    def __init__(self, descriptor: int, libc: ctypes.CDLL, spool: Path):
        self._fd = descriptor
        self._libc = libc
        self._spool = spool
        self._batches: dict[str, int] = {}
        self._poll = select.poll()
        self._poll.register(descriptor, select.POLLIN)

    def _add(self, path: Path, *, required: bool) -> int | None:
        watch = self._libc.inotify_add_watch(
            self._fd, os.fsencode(path), MASK | IN_ONLYDIR | IN_DONT_FOLLOW
        )
        if watch >= 0:
            return watch
        code = ctypes.get_errno()
        # A directory that vanished or is no directory is just not worth watching.
        if not required and code in {errno.ENOENT, errno.ENOTDIR}:
            return None
        raise InotifyUnavailable

    def watch_spool(self) -> None:
        self._add(self._spool, required=True)

    def sync_batches(self, names: set[str]) -> bool:
        """Watch exactly the given waiting batch directories; True if a new watch was added."""
        added = False
        for name in sorted(names - self._batches.keys()):
            watch = self._add(self._spool / name, required=False)
            if watch is not None:
                self._batches[name] = watch
                added = True
        for name in sorted(self._batches.keys() - names):
            self._libc.inotify_rm_watch(self._fd, self._batches.pop(name))
        return added

    def wait(self, timeout: float) -> bool:
        """Block up to ``timeout`` seconds; True when events are queued."""
        return bool(self._poll.poll(max(0.0, timeout) * 1000))

    def drain(self) -> None:
        """Discard all queued events (including overflow markers)."""
        while True:
            try:
                if not os.read(self._fd, _READ_BYTES):
                    return
            except BlockingIOError:
                return

    def close(self) -> None:
        os.close(self._fd)


class EventReader(Notifier):
    """One directory watch with completion evidence; never degrades to polling."""

    def watch_spool(self) -> None:
        mask = MASK | IN_MODIFY | IN_ATTRIB | IN_DELETE_SELF | IN_MOVE_SELF
        if (
            self._libc.inotify_add_watch(
                self._fd, os.fsencode(self._spool), mask | IN_ONLYDIR | IN_DONT_FOLLOW
            )
            < 0
        ):
            raise InotifyUnavailable

    def events(self) -> list[tuple[int, str]]:
        return [(mask, name) for mask, name, _ in self.events_with_cookies()]

    def events_with_cookies(self) -> list[tuple[int, str, int]]:
        """Include rename cookies so callers can identify both ends of their own moves."""
        result = []
        while True:
            try:
                data = os.read(self._fd, _READ_BYTES)
            except BlockingIOError:
                return result
            if not data:
                raise InotifyUnavailable
            offset = 0
            while offset < len(data):
                _, mask, cookie, length = struct.unpack_from("iIII", data, offset)
                offset += 16
                name = os.fsdecode(data[offset : offset + length].split(b"\0", 1)[0])
                offset += length
                if mask & (IN_IGNORED | IN_DELETE_SELF | IN_MOVE_SELF):
                    raise InotifyUnavailable
                result.append((mask, name, cookie))


def open_event_reader(staging: Path | str) -> EventReader:
    return _open(staging, EventReader)


def open_notifier(spool: Path) -> Notifier:
    return _open(spool, Notifier)


def _open(spool: Path, reader_type: type[Notifier]) -> Notifier:
    """Watch the spool top level; raises InotifyUnavailable instead of failing hard."""
    if not sys.platform.startswith("linux"):
        raise InotifyUnavailable
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        libc.inotify_init1.argtypes = [ctypes.c_int]
        libc.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
        libc.inotify_rm_watch.argtypes = [ctypes.c_int, ctypes.c_int]
        descriptor = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
    except (OSError, AttributeError):
        raise InotifyUnavailable from None
    if descriptor < 0:
        raise InotifyUnavailable
    notifier = reader_type(descriptor, libc, spool)
    try:
        notifier.watch_spool()
    except BaseException:
        notifier.close()
        raise
    return notifier
