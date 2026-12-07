"""Recovery requires evidence of a published mail handover (#168)."""

import errno
import os

import pytest

from iceshelf_capture import mail_store
from iceshelf_capture.mail_store import MailStore
from iceshelf_capture.publication import sha256
from tests.mail_helpers import PDF


class Crash(BaseException):
    pass


@pytest.fixture
def dirs(tmp_path):
    staging, state = tmp_path / "staging", tmp_path / "state"
    staging.mkdir()
    state.mkdir()
    return staging, state


def deliver(store):
    return store.deliver(PDF, message_bytes=900, client_ip="127.0.0.1")


def stop_after_rename(dirs, monkeypatch):
    def fault(point):
        if point == "mail-after-rename":
            raise Crash()

    with monkeypatch.context() as patch:
        patch.setattr(mail_store, "fault_point", fault)
        with MailStore(*dirs) as store, pytest.raises(Crash):
            deliver(store)


def test_lost_temporary_before_rename_is_not_delivered(dirs, monkeypatch):
    staging, state = dirs

    def fault(point):
        if point == "mail-after-pending":
            (temporary,) = (staging / ".spcap-mail-private").iterdir()
            temporary.unlink()
            raise Crash()

    with monkeypatch.context() as patch:
        patch.setattr(mail_store, "fault_point", fault)
        with MailStore(*dirs) as store, pytest.raises(Crash):
            deliver(store)
    with MailStore(*dirs) as store:
        (receipt,) = store.recovered
        assert receipt.state == "interrupted" and receipt.sha256 == sha256(PDF)
        assert not list((state / "digests").iterdir())
        assert deliver(store).state == "accepted"


def test_consumed_rename_still_accepted(dirs, monkeypatch):
    staging, state = dirs
    stop_after_rename(dirs, monkeypatch)
    assert len(list((state / "pending").glob("*.verified"))) == 1
    assert len(list((state / "pending").glob("*.visible"))) == 1
    (final,) = staging.glob("mail-*.pdf")
    final.unlink()
    with MailStore(*dirs) as store:
        (receipt,) = store.recovered
        assert receipt.state == "accepted"
        assert (state / "digests" / sha256(PDF)).exists()
        assert deliver(store).state == "duplicate"
    assert not list((state / "pending").iterdir())
    with MailStore(*dirs) as store:
        assert store.recovered == [] and not store._unresolved()


def test_visible_file_still_present_completes_once(dirs, monkeypatch):
    staging, state = dirs
    stop_after_rename(dirs, monkeypatch)
    (final,) = staging.glob("mail-*.pdf")
    with MailStore(*dirs) as store:
        (receipt,) = store.recovered
        assert receipt.state == "accepted" and receipt.staging_name == final.name
        assert deliver(store).state == "duplicate"
    assert not list((state / "pending").iterdir())
    with MailStore(*dirs) as store:
        assert store.recovered == [] and not store._unresolved()


def stop_before_visible(dirs, monkeypatch):
    real_rename = mail_store.MailStore._rename

    def rename_then_crash(self, temporary, final):
        real_rename(self, temporary, final)
        raise Crash()

    with monkeypatch.context() as patch:
        patch.setattr(mail_store.MailStore, "_rename", rename_then_crash)
        with MailStore(*dirs) as store, pytest.raises(Crash):
            deliver(store)


def test_matching_file_in_rename_visible_window_is_accepted(dirs, monkeypatch):
    stop_before_visible(dirs, monkeypatch)
    _, state = dirs
    assert len(list((state / "pending").glob("*.verified"))) == 1
    assert not list((state / "pending").glob("*.visible"))
    with MailStore(*dirs) as store:
        assert [r.state for r in store.recovered] == ["accepted"]


def test_consumed_in_rename_visible_window_is_interrupted(dirs, monkeypatch):
    staging, state = dirs
    stop_before_visible(dirs, monkeypatch)
    (final,) = staging.glob("mail-*.pdf")
    final.unlink()
    with MailStore(*dirs) as store:
        assert [r.state for r in store.recovered] == ["interrupted"]
        assert not list((state / "digests").iterdir())
        assert deliver(store).state == "accepted"


@pytest.mark.parametrize("kind", ["symlink", "fifo", "wrong_size", "wrong_hash"])
def test_unverifiable_final_is_not_accepted(dirs, monkeypatch, kind):
    staging, state = dirs
    stop_before_visible(dirs, monkeypatch)
    (final,) = staging.glob("mail-*.pdf")
    final.unlink()
    target = state / "target"
    if kind == "symlink":
        target.write_bytes(b"untouched")
        final.symlink_to(target)
    elif kind == "fifo":
        os.mkfifo(final)
    elif kind == "wrong_size":
        final.write_bytes(b"wrong size")
    else:
        final.write_bytes(b"x" * len(PDF))
    with MailStore(*dirs) as store:
        (receipt,) = store.recovered
        assert receipt.state == "interrupted" and receipt.sha256 == sha256(PDF)
        assert not list((state / "digests").iterdir())
    assert not final.is_symlink() and not final.exists()
    if kind == "symlink":
        assert target.read_bytes() == b"untouched"
    assert not list((state / "pending").iterdir())


def test_visible_with_temporary_is_interrupted_before_cleanup(dirs, monkeypatch):
    staging, state = dirs

    def fault(point):
        if point == "mail-after-pending":
            raise Crash()

    with monkeypatch.context() as patch:
        patch.setattr(mail_store, "fault_point", fault)
        with MailStore(*dirs) as store, pytest.raises(Crash):
            deliver(store)
    (pending,) = (state / "pending").glob("*.json")
    (state / "pending" / f"{pending.stem}.visible").write_bytes(b"{}")
    (temporary,) = (staging / ".spcap-mail-private").iterdir()
    real_publish = MailStore._publish
    observed = []

    def observe(self, directory, name, value):
        if directory == self.receipts and name == pending.name:
            observed.append(temporary.exists())
        return real_publish(self, directory, name, value)

    with monkeypatch.context() as patch:
        patch.setattr(MailStore, "_publish", observe)
        with MailStore(*dirs) as store:
            (receipt,) = store.recovered
            assert receipt.state == "interrupted" and receipt.sha256 == sha256(PDF)
            assert not list((state / "digests").iterdir())
            assert deliver(store).state == "accepted"
    assert observed == [True]
    assert not temporary.exists()


def test_staging_fsync_precedes_visible(dirs, monkeypatch):
    events = []
    with MailStore(*dirs) as store:
        real_fsync = mail_store.fsync_directory
        real_publish = store._publish

        def sync(directory):
            if directory == store.staging:
                events.append("staging")
            return real_fsync(directory)

        def publish(directory, name, value):
            if name.endswith(".visible"):
                events.append("visible")
            return real_publish(directory, name, value)

        monkeypatch.setattr(mail_store, "fsync_directory", sync)
        monkeypatch.setattr(store, "_publish", publish)
        deliver(store)
    assert events == ["staging", "visible"]


def test_staging_fsync_failure_keeps_pending_without_visible(dirs, monkeypatch):
    _, state = dirs
    with MailStore(*dirs) as store:
        real_fsync = mail_store.fsync_directory

        def sync(directory):
            if directory == store.staging:
                raise OSError(5, "staging failure")
            return real_fsync(directory)

        monkeypatch.setattr(mail_store, "fsync_directory", sync)
        with pytest.raises(OSError):
            deliver(store)
        assert len(list((state / "pending").glob("*.json"))) == 1
        assert len(list((state / "pending").glob("*.verified"))) == 1
        assert not list((state / "pending").glob("*.visible"))
        assert not list((state / "digests").iterdir())


def test_matching_file_recovery_latches_before_digest_crash(dirs, monkeypatch):
    staging, state = dirs
    stop_before_visible(dirs, monkeypatch)

    def fault(point):
        if point == "mail-before-receipt":
            raise Crash()

    with monkeypatch.context() as patch:
        patch.setattr(mail_store, "fault_point", fault)
        with pytest.raises(Crash):
            with MailStore(*dirs):
                pass
    assert (state / "digests" / sha256(PDF)).exists()
    assert len(list((state / "pending").glob("*.visible"))) == 1
    (final,) = staging.glob("mail-*.pdf")
    final.unlink()
    with MailStore(*dirs) as store:
        (receipt,) = store.recovered
        assert receipt.state == "accepted"
        assert deliver(store).state == "duplicate"


def test_matching_file_without_verified_is_interrupted(dirs, monkeypatch):
    staging, state = dirs
    stop_before_visible(dirs, monkeypatch)
    (verified,) = (state / "pending").glob("*.verified")
    verified.unlink()
    (final,) = staging.glob("mail-*.pdf")
    with MailStore(*dirs) as store:
        (receipt,) = store.recovered
        assert receipt.state == "interrupted" and receipt.sha256 == sha256(PDF)
        assert not list((state / "digests").iterdir())
    assert final.read_bytes() == PDF


def test_unlink_failure_keeps_evidence_for_retry(dirs, monkeypatch):
    staging, state = dirs
    stop_before_visible(dirs, monkeypatch)
    (final,) = staging.glob("mail-*.pdf")
    final.write_bytes(b"x" * len(PDF))
    with monkeypatch.context() as patch:
        real_unlink = mail_store._unlink

        def unlink(name, directory):
            if name == final.name:
                raise OSError(errno.EIO, "unlink failure")
            return real_unlink(name, directory)

        patch.setattr(mail_store, "_unlink", unlink)
        with pytest.raises(mail_store.CaptureError):
            with MailStore(*dirs):
                pass
    assert final.exists()
    assert len(list((state / "pending").glob("*.json"))) == 1
    assert len(list((state / "pending").glob("*.verified"))) == 1
    assert not list((state / "receipts").iterdir())
    with MailStore(*dirs) as store:
        assert [r.state for r in store.recovered] == ["interrupted"]
    assert not final.exists()


def test_read_error_keeps_evidence_for_retry(dirs, monkeypatch):
    staging, state = dirs
    with MailStore(*dirs) as store:
        stop = mail_store.fault_point

        def fault(point):
            if point == "mail-after-rename":
                raise Crash()
            stop(point)

        with monkeypatch.context() as patch:
            patch.setattr(mail_store, "fault_point", fault)
            with pytest.raises(Crash):
                deliver(store)
        (visible,) = (state / "pending").glob("*.visible")
        visible.unlink()
        (final,) = staging.glob("mail-*.pdf")
        real_open = os.open

        def open_file(path, flags, *args, **kwargs):
            if path == final.name and kwargs.get("dir_fd") == store.staging:
                raise OSError(errno.EIO, "read failure")
            return real_open(path, flags, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(os, "open", open_file)
            with pytest.raises(OSError) as error:
                store.recover()
            assert error.value.errno == errno.EIO
        assert final.read_bytes() == PDF
        assert len(list((state / "pending").glob("*.json"))) == 1
        assert len(list((state / "pending").glob("*.verified"))) == 1
        assert not list((state / "pending").glob("*.visible"))
        assert not list((state / "receipts").iterdir())


def test_recovery_staging_fsync_precedes_visible(dirs, monkeypatch):
    stop_before_visible(dirs, monkeypatch)
    events = []
    real_sync = mail_store.fsync_directory
    real_publish = MailStore._publish

    def sync(directory):
        if staging_fd and directory == staging_fd[0]:
            events.append("staging")
        return real_sync(directory)

    def publish(self, directory, name, value):
        if name.endswith(".visible"):
            events.append("visible")
        return real_publish(self, directory, name, value)

    with monkeypatch.context() as patch:
        staging_fd = []
        real_recover = MailStore.recover

        def recover(self):
            staging_fd.append(self.staging)
            return real_recover(self)

        patch.setattr(MailStore, "recover", recover)
        patch.setattr(mail_store, "fsync_directory", sync)
        patch.setattr(MailStore, "_publish", publish)
        with MailStore(*dirs):
            pass
    assert events == ["staging", "visible"]


def test_orphan_markers_are_removed_and_do_not_remain_unresolved(dirs):
    _, state = dirs
    with MailStore(*dirs):
        pass
    for suffix in ("verified", "visible"):
        (state / "pending" / f"ml-orphan.{suffix}").write_bytes(b"")
    with MailStore(*dirs) as store:
        assert store.recovered == [] and not store._unresolved()
    assert not list((state / "pending").iterdir())
    with MailStore(*dirs) as store:
        assert store.recovered == [] and not store._unresolved()
