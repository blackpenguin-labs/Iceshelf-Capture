"""Descriptor ownership and failure boundaries during mail handover (#167)."""

import errno
import os
from types import SimpleNamespace

import pytest

from iceshelf_capture import mail_store
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.mail_store import MailStore
from tests.mail_helpers import PDF
from tests.test_mail_handover_binding import dirs as dirs


def deliver(store):
    return store.deliver(PDF, message_bytes=900, client_ip="127.0.0.1")


class TrackedOS:
    def __init__(self, store, mode):
        self.store = store
        self.mode = mode
        self.writer = None
        self.reader = None
        self.closes = []

    def __getattr__(self, name):
        return getattr(os, name)

    def open(self, path, flags, *args, **kwargs):
        if kwargs.get("dir_fd") == self.store.private and flags & os.O_ACCMODE == os.O_RDONLY:
            if self.mode == "open":
                raise OSError(errno.EIO, "open failure")
            self.reader = os.open(path, flags, *args, **kwargs)
            return self.reader
        return os.open(path, flags, *args, **kwargs)

    def fstat(self, fd):
        info = os.fstat(fd)
        if fd == self.reader and self.mode == "inode":
            return SimpleNamespace(st_dev=info.st_dev, st_ino=info.st_ino + 1)
        return info

    def close(self, fd):
        if fd == self.writer or fd == self.reader:
            self.closes.append(fd)
        if fd == self.writer and self.mode == "close":
            if self.closes.count(fd) == 1:
                os.close(fd)
                raise OSError(errno.EIO, "close failure")
            return  # Avoid actually closing a potentially reused descriptor in the old code.
        os.close(fd)


def track_descriptors(store, monkeypatch, mode):
    tracked = TrackedOS(store, mode)
    write = store._write_temporary

    def write_temporary(name, data):
        tracked.writer = write(name, data)
        return tracked.writer

    monkeypatch.setattr(store, "_write_temporary", write_temporary)
    monkeypatch.setattr(mail_store, "os", tracked)
    return tracked


def test_failed_writer_close_does_not_close_writer_twice_or_leak_reader(dirs, monkeypatch):
    staging, state = dirs
    with MailStore(*dirs) as store:
        with monkeypatch.context() as patch:
            tracked = track_descriptors(store, patch, "close")
            try:
                with pytest.raises(CaptureError):
                    deliver(store)
                assert tracked.reader is not None
                assert tracked.closes.count(tracked.writer) == 1
                assert tracked.closes.count(tracked.reader) == 1
            finally:
                if tracked.reader is not None and tracked.reader not in tracked.closes:
                    os.close(tracked.reader)
        assert not list((state / "pending").iterdir())
        assert not list(staging.glob("mail-*.pdf"))


def test_memory_error_after_rename_keeps_pending_for_recovery(dirs, monkeypatch):
    staging, state = dirs
    with MailStore(*dirs) as store:
        real_open = os.open

        def open_file(path, flags, *args, **kwargs):
            if kwargs.get("dir_fd") == store.staging and str(path).startswith("mail-"):
                raise MemoryError("post-rename failure")
            return real_open(path, flags, *args, **kwargs)

        with monkeypatch.context() as patch:
            tracked = TrackedOS(store, "memory")
            tracked.open = open_file
            patch.setattr(mail_store, "os", tracked)
            with pytest.raises(MemoryError):
                deliver(store)
        assert len(list((state / "pending").glob("*.json"))) == 1
        assert len(list((state / "pending").glob("*.verified"))) == 1
        (final,) = staging.glob("mail-*.pdf")
        assert final.read_bytes() == PDF
        assert not list((state / "receipts").iterdir())
        assert not list((state / "digests").iterdir())
        assert [receipt.state for receipt in store.recover()] == ["accepted"]
        assert final.read_bytes() == PDF


@pytest.mark.parametrize("mode", ["open", "inode"])
def test_read_descriptor_verification_failure_cleans_up(dirs, monkeypatch, mode):
    staging, state = dirs
    with MailStore(*dirs) as store:
        with monkeypatch.context() as patch:
            tracked = track_descriptors(store, patch, mode)
            with pytest.raises(CaptureError):
                deliver(store)
            assert tracked.closes.count(tracked.writer) == 1
            if mode == "inode":
                assert tracked.reader is not None
                assert tracked.closes.count(tracked.reader) == 1
            else:
                assert tracked.reader is None
        assert not list((state / "pending").iterdir())
        assert not list(staging.glob("mail-*.pdf"))
        assert not list((state / "receipts").iterdir())
        assert not list((state / "digests").iterdir())


def test_missing_final_after_rename_discards_pending(dirs, monkeypatch):
    staging, state = dirs
    with MailStore(*dirs) as store:
        real_rename = store._rename

        def rename_then_remove(temporary, final):
            real_rename(temporary, final)
            os.unlink(final, dir_fd=store.staging)

        monkeypatch.setattr(store, "_rename", rename_then_remove)
        with pytest.raises(CaptureError):
            deliver(store)
        assert not list((state / "pending").iterdir())
        assert not list(staging.glob("mail-*.pdf"))
        assert not list((state / "receipts").iterdir())
        assert not list((state / "digests").iterdir())


def test_failed_rename_discards_pending(dirs, monkeypatch):
    staging, state = dirs
    with MailStore(*dirs) as store:

        def fail_rename(temporary, final):
            raise CaptureError("rename failure")

        monkeypatch.setattr(store, "_rename", fail_rename)
        with pytest.raises(CaptureError, match="rename failure"):
            deliver(store)
        assert not list((state / "pending").iterdir())
        assert not list(staging.glob("mail-*.pdf"))
