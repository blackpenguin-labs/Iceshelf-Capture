"""Binding the received PDF to its staging handover (#167)."""

import errno
import json
import os

import pytest

from iceshelf_capture import inotify_linux as ino
from iceshelf_capture import mail_store
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.intake_snapshot import identity_of
from iceshelf_capture.mail_store import MailStore
from iceshelf_capture.models_intake import is_in_progress_name
from iceshelf_capture.promote_state import CompletionState
from iceshelf_capture.publication import sha256
from tests.mail_helpers import PDF
from tests.prerequisite_helpers import skip_or_fail


@pytest.fixture
def dirs(tmp_path):
    staging, state = tmp_path / "staging", tmp_path / "state"
    staging.mkdir()
    state.mkdir()
    return staging, state


def test_replaced_temporary_between_pending_and_rename_is_not_accepted(dirs, monkeypatch):
    staging, state = dirs

    def replace(point):
        if point == "mail-after-pending":
            (temporary,) = (staging / ".spcap-mail-private").iterdir()
            temporary.unlink()
            temporary.write_bytes(b"replacement")

    with MailStore(staging, state) as store:
        monkeypatch.setattr(mail_store, "fault_point", replace)
        with pytest.raises(CaptureError):
            store.deliver(PDF, message_bytes=900, client_ip="127.0.0.1")
        assert not list((state / "digests").iterdir())
        assert not list((state / "receipts").glob("*.json"))
        assert not list(staging.glob("mail-*.pdf"))
        monkeypatch.undo()
        assert store.deliver(PDF, message_bytes=900, client_ip="127.0.0.1").state == "accepted"


def test_pending_window_without_replacement_accepts(dirs, monkeypatch):
    staging, state = dirs
    seen = []

    def observe(point):
        if point == "mail-after-pending":
            seen.extend((staging / ".spcap-mail-private").iterdir())

    monkeypatch.setattr(mail_store, "fault_point", observe)
    with MailStore(staging, state) as store:
        receipt = store.deliver(PDF, message_bytes=900, client_ip="127.0.0.1")
    assert len(seen) == 1
    assert (staging / receipt.staging_name).read_bytes() == PDF
    assert receipt.sha256 == sha256(PDF)
    stored = json.loads((state / "receipts" / f"{receipt.id}.json").read_bytes())
    assert stored["sha256"] == sha256(PDF)


def test_replaced_after_verification_is_not_accepted(dirs, monkeypatch):
    staging, state = dirs
    original = mail_store.fs_linux.rename_noreplace

    def replace_before_rename(source, destination, *, src_dir_fd, dst_dir_fd):
        import os

        os.unlink(source, dir_fd=src_dir_fd)
        fd = os.open(source, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=src_dir_fd)
        try:
            os.write(fd, b"replacement")
        finally:
            os.close(fd)
        original(source, destination, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    with MailStore(staging, state) as store:
        with monkeypatch.context() as patch:
            patch.setattr(mail_store.fs_linux, "rename_noreplace", replace_before_rename)
            with pytest.raises(CaptureError):
                store.deliver(PDF, message_bytes=900, client_ip="127.0.0.1")
        assert not list(staging.glob("mail-*.pdf"))
        assert not list((state / "pending").iterdir())
        assert not list((state / "digests").iterdir())
        assert not list((state / "receipts").iterdir())
        assert store.deliver(PDF, message_bytes=900, client_ip="127.0.0.1").state == "accepted"


def replace_final_after_rename(monkeypatch, data):
    original = MailStore._rename

    def replace(store, temporary, final):
        original(store, temporary, final)
        os.unlink(final, dir_fd=store.staging)
        fd = os.open(final, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=store.staging)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)

    monkeypatch.setattr(MailStore, "_rename", replace)


def test_failed_final_unlink_keeps_pending_for_recovery(dirs, monkeypatch):
    staging, state = dirs
    with MailStore(*dirs) as store:
        with monkeypatch.context() as patch:
            replace_final_after_rename(patch, b"replacement")
            real_unlink = mail_store._unlink

            def unlink(name, directory):
                if directory == store.staging:
                    raise OSError(errno.EIO, "unlink failed")
                return real_unlink(name, directory)

            patch.setattr(mail_store, "_unlink", unlink)
            with pytest.raises(CaptureError):
                store.deliver(PDF, message_bytes=900, client_ip="127.0.0.1")
        assert len(list((state / "pending").glob("*.json"))) == 1
        assert len(list((state / "pending").glob("*.verified"))) == 1
        assert not list((state / "pending").glob("*.visible"))
        assert not list((state / "receipts").iterdir())
        assert not list((state / "digests").iterdir())
        assert len(list(staging.glob("mail-*.pdf"))) == 1
        (receipt,) = store.recover()
        assert receipt.state == "interrupted" and receipt.sha256 == sha256(PDF)
        assert not list(staging.glob("mail-*.pdf"))
        assert not list((state / "pending").iterdir())
        assert (state / "receipts" / f"{receipt.id}.json").exists()


def test_failed_fsync_after_final_unlink_keeps_pending(dirs, monkeypatch):
    staging, state = dirs
    with MailStore(*dirs) as store:
        with monkeypatch.context() as patch:
            replace_final_after_rename(patch, b"replacement")
            real_sync = mail_store.fsync_directory

            def sync(directory):
                if directory == store.staging:
                    raise OSError(errno.EIO, "sync failed")
                return real_sync(directory)

            patch.setattr(mail_store, "fsync_directory", sync)
            with pytest.raises(CaptureError):
                store.deliver(PDF, message_bytes=900, client_ip="127.0.0.1")
        assert not list(staging.glob("mail-*.pdf"))
        assert len(list((state / "pending").glob("*.json"))) == 1
        assert len(list((state / "pending").glob("*.verified"))) == 1
        assert not list((state / "receipts").iterdir())
        assert not list((state / "digests").iterdir())


def test_identical_replacement_of_temporary_is_refused(dirs, monkeypatch):
    staging, state = dirs

    def replace(point):
        if point == "mail-after-pending":
            (temporary,) = (staging / ".spcap-mail-private").iterdir()
            temporary.unlink()
            temporary.write_bytes(PDF)

    with MailStore(*dirs) as store:
        monkeypatch.setattr(mail_store, "fault_point", replace)
        with pytest.raises(CaptureError, match="Mail temporary was replaced"):
            store.deliver(PDF, message_bytes=900, client_ip="127.0.0.1")
        assert not list(staging.glob("mail-*.pdf"))
        assert not list((state / "pending").iterdir())
        assert not list((state / "receipts").iterdir())


def test_identical_replacement_of_final_is_refused(dirs, monkeypatch):
    staging, state = dirs
    with MailStore(*dirs) as store:
        replace_final_after_rename(monkeypatch, PDF)
        with pytest.raises(CaptureError):
            store.deliver(PDF, message_bytes=900, client_ip="127.0.0.1")
        assert not list(staging.glob("mail-*.pdf"))
        assert not list((state / "pending").iterdir())
        assert not list((state / "receipts").iterdir())


def test_real_inotify_sees_atomic_mail_publication(dirs):
    staging, _ = dirs
    try:
        reader = ino.open_event_reader(staging)
    except ino.InotifyUnavailable:
        skip_or_fail("Real inotify unavailable")
    try:
        with MailStore(*dirs) as store:
            receipt = store.deliver(PDF, message_bytes=900, client_ip="127.0.0.1")
        events = reader.events()
    finally:
        reader.close()
    final = receipt.staging_name
    assert any(mask & ino.IN_MOVED_TO and name == final for mask, name in events)
    assert not any(mask & ino.IN_CLOSE_WRITE and name == final for mask, name in events)
    assert any(name == ".spcap-mail-private" for _, name in events)
    completion = CompletionState()
    for mask, name in events:
        if name and is_in_progress_name(name):
            continue
        identity = identity_of((staging / name).stat()) if name else None
        completion.event(mask, name, 0, identity)
    assert completion.files[final].state == "closed"
    assert ".spcap-mail-private" not in completion.files


@pytest.mark.parametrize("kind", ["symlink", "file", "insecure"])
def test_private_directory_rejects_symlink_or_file(dirs, kind):
    staging, state = dirs
    private = staging / ".spcap-mail-private"
    if kind == "symlink":
        private.symlink_to(state, target_is_directory=True)
    elif kind == "file":
        private.write_bytes(b"")
    else:
        private.mkdir(mode=0o755)
        private.chmod(0o755)
    with pytest.raises(CaptureError):
        with MailStore(staging, state):
            pass
