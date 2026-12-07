"""Recovery durability and final-file read failures (#168)."""

import errno
import os

import pytest

from iceshelf_capture import mail_store
from iceshelf_capture.mail_store import MailStore
from tests.test_mail_recovery_evidence import Crash, deliver, stop_after_rename
from tests.test_mail_recovery_evidence import dirs as dirs


def test_retry_syncs_staging_before_interrupted_receipt(dirs, monkeypatch):
    staging, state = dirs
    with MailStore(*dirs) as store:
        real_rename = store._rename

        def rename_then_crash(temporary, final):
            real_rename(temporary, final)
            raise Crash()

        with monkeypatch.context() as patch:
            patch.setattr(store, "_rename", rename_then_crash)
            with pytest.raises(Crash):
                deliver(store)
        (final,) = staging.glob("mail-*.pdf")
        final.write_bytes(b"wrong")
        real_sync = mail_store.fsync_directory
        real_publish = store._publish
        events = []

        def fail_sync(directory):
            if directory == store.staging:
                assert not final.exists()
                raise OSError(errno.EIO, "staging failure")
            return real_sync(directory)

        with monkeypatch.context() as patch:
            patch.setattr(mail_store, "fsync_directory", fail_sync)
            with pytest.raises(OSError, match="staging failure"):
                store.recover()
        assert len(list((state / "pending").glob("*.json"))) == 1
        assert not list((state / "receipts").iterdir())

        def sync(directory):
            if directory == store.staging:
                events.append("staging")
            return real_sync(directory)

        def publish(directory, name, value):
            if directory == store.receipts:
                assert value["state"] == "interrupted"
                events.append("receipt")
            return real_publish(directory, name, value)

        with monkeypatch.context() as patch:
            patch.setattr(mail_store, "fsync_directory", sync)
            patch.setattr(store, "_publish", publish)
            assert [r.state for r in store.recover()] == ["interrupted"]
        assert events == ["staging", "receipt"]


@pytest.mark.parametrize("operation", ["read", "fstat"])
def test_final_read_errors_propagate(dirs, monkeypatch, operation):
    staging, state = dirs
    with MailStore(*dirs) as store:
        real_rename = store._rename

        def rename_then_crash(temporary, final):
            real_rename(temporary, final)
            raise Crash()

        with monkeypatch.context() as patch:
            patch.setattr(store, "_rename", rename_then_crash)
            with pytest.raises(Crash):
                deliver(store)
        (final,) = staging.glob("mail-*.pdf")
        real_open = os.open
        real_operation = getattr(os, operation)
        final_fds = set()

        def open_file(path, flags, *args, **kwargs):
            fd = real_open(path, flags, *args, **kwargs)
            if path == final.name and kwargs.get("dir_fd") == store.staging:
                final_fds.add(fd)
            return fd

        def fail_final(fd, *args):
            if fd in final_fds:
                raise OSError(errno.EIO, "final read failure")
            return real_operation(fd, *args)

        with monkeypatch.context() as patch:
            patch.setattr(os, "open", open_file)
            patch.setattr(os, operation, fail_final)
            with pytest.raises(OSError, match="final read failure"):
                store.recover()
        assert final.exists()
        assert len(list((state / "pending").glob("*.json"))) == 1
        assert len(list((state / "pending").glob("*.verified"))) == 1
        assert not list((state / "receipts").iterdir())
        assert not list((state / "digests").iterdir())


def test_visible_recovery_sync_failure_keeps_evidence(dirs, monkeypatch):
    _, state = dirs
    stop_after_rename(dirs, monkeypatch)
    with monkeypatch.context() as patch:
        real_sync = mail_store.fsync_directory
        real_recover = MailStore.recover

        def recover(self):
            def sync(directory):
                if directory == self.staging:
                    raise OSError(errno.EIO, "staging failure")
                return real_sync(directory)

            patch.setattr(mail_store, "fsync_directory", sync)
            return real_recover(self)

        patch.setattr(MailStore, "recover", recover)
        with pytest.raises(mail_store.CaptureError):
            with MailStore(*dirs):
                pass
    assert len(list((state / "pending").glob("*.json"))) == 1
    assert len(list((state / "pending").glob("*.visible"))) == 1
    assert not list((state / "digests").iterdir())
    assert not list((state / "receipts").iterdir())
