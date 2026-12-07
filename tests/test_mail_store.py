"""Atomic staging handover, receipts, and crash recovery of the mail receiver (#67)."""

import json

import pytest

from iceshelf_capture import mail_store
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.mail_store import MailStore, staging_name, temporary_name
from iceshelf_capture.publication import sha256
from tests.mail_helpers import PDF


class Crash(BaseException):
    """Stands in for SIGKILL: no `except Exception` cleanup runs."""


@pytest.fixture
def dirs(tmp_path):
    staging, state = tmp_path / "staging", tmp_path / "mail-state"
    staging.mkdir()
    state.mkdir()
    return staging, state


def crash_at(monkeypatch, point):
    def fault(name):
        if name == point:
            raise Crash(name)

    monkeypatch.setattr(mail_store, "fault_point", fault)


def receipts(state):
    return [json.loads(p.read_bytes()) for p in sorted((state / "receipts").glob("*.json"))]


def test_deliver_stages_final_name_and_publishes_receipt(dirs):
    staging, state = dirs
    with MailStore(staging, state) as store:
        receipt = store.deliver(PDF, message_bytes=900, client_ip="127.0.0.1")
    assert receipt.state == "accepted" and receipt.sha256 == sha256(PDF)
    assert receipt.staging_name == staging_name(receipt.id)
    assert receipt.staging_name.startswith("mail-") and receipt.staging_name.endswith(".pdf")
    assert [p.name for p in staging.glob("mail-*.pdf")] == [receipt.staging_name]
    assert (staging / receipt.staging_name).read_bytes() == PDF
    assert oct((staging / receipt.staging_name).stat().st_mode & 0o777) in {"0o640", "0o600"}
    (stored,) = receipts(state)
    assert stored == receipt.model_dump(mode="json")
    assert stored["schema_version"] == "mail-receipt/1"
    assert not list((state / "pending").iterdir())
    assert json.loads((state / "digests" / receipt.sha256).read_bytes()) == {"id": receipt.id}


def test_setgid_staging_accepts_private_directory(dirs):
    staging, state = dirs
    staging.chmod(0o2775)
    with MailStore(staging, state) as store:
        receipt = store.deliver(PDF, message_bytes=900, client_ip="127.0.0.1")
    assert receipt.state == "accepted"
    assert (staging / receipt.staging_name).read_bytes() == PDF


def test_wider_private_directory_is_rejected(dirs):
    staging, state = dirs
    private = staging / ".spcap-mail-private"
    private.mkdir()
    private.chmod(0o750)
    with pytest.raises(CaptureError, match="must be private"):
        with MailStore(staging, state):
            pass


@pytest.mark.parametrize("replacement", [b"X" * len(PDF), PDF + b"X"], ids=["rewrite", "grow"])
def test_same_inode_mutation_after_precheck_is_rejected(dirs, monkeypatch, replacement):
    staging, state = dirs
    with MailStore(staging, state) as store:
        rename = store._rename

        def mutate_after_rename(temporary, final):
            rename(temporary, final)
            path = staging / final
            before = path.stat().st_ino
            path.write_bytes(replacement)
            assert path.stat().st_ino == before

        with monkeypatch.context() as patch:
            patch.setattr(store, "_rename", mutate_after_rename)
            with pytest.raises(CaptureError, match="Cannot verify published"):
                store.deliver(PDF, message_bytes=900, client_ip="127.0.0.1")
        assert not list(staging.glob("mail-*.pdf"))
        assert not list((state / "digests").iterdir())
        assert not list((state / "pending").iterdir())
        retry = store.deliver(PDF, message_bytes=900, client_ip="127.0.0.1")
    assert retry.state == "accepted"


def test_receipt_holds_no_message_text(dirs):
    staging, state = dirs
    with MailStore(staging, state) as store:
        store.reject("other_attachment", message_bytes=10, client_ip="2001:DB8::0001")
    (stored,) = receipts(state)
    assert set(stored) == {
        "schema_version",
        "id",
        "state",
        "reason",
        "client_ip",
        "message_bytes",
        "pdf_bytes",
        "sha256",
        "staging_name",
        "duplicate_of",
        "recovered",
    }
    assert stored["state"] == "rejected" and stored["reason"] == "other_attachment"
    assert stored["client_ip"] == "2001:db8::1"
    assert not list(staging.glob("mail-*.pdf"))


def test_identical_resend_is_a_duplicate_without_a_second_file(dirs):
    staging, state = dirs
    with MailStore(staging, state) as store:
        first = store.deliver(PDF, message_bytes=900, client_ip="127.0.0.1")
        second = store.deliver(PDF, message_bytes=900, client_ip="127.0.0.1")
    assert second.state == "duplicate" and second.duplicate_of == first.id
    assert second.staging_name is None
    assert [p.name for p in staging.glob("mail-*.pdf")] == [first.staging_name]
    assert sorted(r["state"] for r in receipts(state)) == ["accepted", "duplicate"]


def test_state_lock_is_exclusive(dirs):
    with MailStore(*dirs):
        with pytest.raises(CaptureError, match="Another mail receiver"):
            MailStore(*dirs).__enter__()


@pytest.mark.parametrize(
    ("staging", "state"),
    [("same", "same"), ("outer", "outer/inner"), ("missing", "state")],
)
def test_roots_must_be_distinct_existing_directories(tmp_path, staging, state):
    for name in {"same", "outer", "outer/inner", "state"}:
        (tmp_path / name).mkdir(parents=True, exist_ok=True)
    with pytest.raises(CaptureError):
        MailStore(tmp_path / staging, tmp_path / state)


def test_failed_rename_leaves_staging_untouched(dirs, monkeypatch):
    staging, state = dirs

    def refuse(*_args, **_kwargs):
        raise OSError(18, "Invalid cross-device link")

    monkeypatch.setattr(mail_store.fs_linux, "rename_noreplace", refuse)
    with MailStore(staging, state) as store:
        with pytest.raises(CaptureError):
            store.deliver(PDF, message_bytes=900, client_ip="127.0.0.1")
    assert not list(staging.glob("mail-*.pdf"))
    assert not list((state / "pending").iterdir()) and not receipts(state)


def test_crash_after_temporary_write_is_swept_without_receipt(dirs, monkeypatch):
    staging, state = dirs
    crash_at(monkeypatch, "mail-after-temporary")
    with MailStore(staging, state) as store, pytest.raises(Crash):
        store.deliver(PDF, message_bytes=900, client_ip="127.0.0.1")
    (leftover,) = (staging / ".spcap-mail-private").iterdir()
    assert leftover.name.startswith(".spcap-mail-")
    monkeypatch.undo()
    with MailStore(staging, state) as store:
        assert store.recovered == []
    assert not list((staging / ".spcap-mail-private").iterdir()) and not receipts(state)


def test_crash_before_rename_recovers_as_interrupted(dirs, monkeypatch):
    staging, state = dirs
    crash_at(monkeypatch, "mail-after-pending")
    with MailStore(staging, state) as store, pytest.raises(Crash):
        store.deliver(PDF, message_bytes=900, client_ip="127.0.0.1")
    monkeypatch.undo()
    with MailStore(staging, state) as store:
        (receipt,) = store.recovered
    assert receipt.state == "interrupted" and receipt.recovered
    assert receipt.staging_name is None
    assert not list(staging.glob("mail-*.pdf"))
    assert not list((state / "pending").iterdir())
    assert [r["state"] for r in receipts(state)] == ["interrupted"]
    assert not list((state / "digests").iterdir())


@pytest.mark.parametrize("point", ["mail-after-rename", "mail-before-receipt"])
def test_crash_after_rename_completes_receipt_once(dirs, monkeypatch, point):
    staging, state = dirs
    crash_at(monkeypatch, point)
    with MailStore(staging, state) as store, pytest.raises(Crash):
        store.deliver(PDF, message_bytes=900, client_ip="127.0.0.1")
    (staged,) = staging.glob("mail-*.pdf")
    assert not staged.name.startswith(".")
    monkeypatch.undo()
    with MailStore(staging, state) as store:
        (receipt,) = store.recovered
        assert receipt.state == "accepted" and receipt.recovered
        assert receipt.staging_name == staged.name
        resend = store.deliver(PDF, message_bytes=900, client_ip="127.0.0.1")
    assert resend.state == "duplicate" and resend.duplicate_of == receipt.id
    assert [p.name for p in staging.glob("mail-*.pdf")] == [staged.name]
    assert sorted(r["state"] for r in receipts(state)) == ["accepted", "duplicate"]
    with MailStore(staging, state) as store:
        assert store.recovered == []


def test_recovery_after_promoter_took_the_file(dirs, monkeypatch):
    staging, state = dirs
    crash_at(monkeypatch, "mail-after-rename")
    with MailStore(staging, state) as store, pytest.raises(Crash):
        store.deliver(PDF, message_bytes=900, client_ip="127.0.0.1")
    for path in staging.glob("mail-*.pdf"):
        path.unlink()  # the promoter renamed it into the spool
    monkeypatch.undo()
    with MailStore(staging, state) as store:
        (receipt,) = store.recovered
    assert receipt.state == "accepted"


def test_recovery_sweeps_publication_leftovers(dirs):
    staging, state = dirs
    with MailStore(staging, state):
        pass
    leftover = state / "receipts" / ".spdf-0123"
    leftover.write_bytes(b"{")
    with MailStore(staging, state):
        pass
    assert not leftover.exists()


def test_fsync_failure_after_rename_keeps_pending_and_next_delivery_resolves_it(dirs, monkeypatch):
    staging, state = dirs
    real_fsync = mail_store.fsync_directory
    armed = {"on": False}

    real_rename = MailStore._rename

    def rename_and_arm(store, temporary, final):
        real_rename(store, temporary, final)
        armed["on"] = True

    def fail_once_after_rename(target):
        if armed["on"]:
            armed["on"] = False
            raise OSError(5, "Input/output error")
        real_fsync(target)

    monkeypatch.setattr(MailStore, "_rename", rename_and_arm)
    monkeypatch.setattr(mail_store, "fsync_directory", fail_once_after_rename)
    with MailStore(staging, state) as store:
        with pytest.raises(OSError):
            store.deliver(PDF, message_bytes=900, client_ip="127.0.0.1")
        (staged,) = staging.glob("mail-*.pdf")
        assert not staged.name.startswith(".")
        assert len(list((state / "pending").glob("*.json"))) == 1  # evidence kept
        resend = store.deliver(PDF, message_bytes=900, client_ip="127.0.0.1")
        (recovered,) = store.recovered
    assert recovered.state == "accepted" and recovered.staging_name == staged.name
    assert resend.state == "duplicate" and resend.duplicate_of == recovered.id
    assert [p.name for p in staging.glob("mail-*.pdf")] == [staged.name]
    assert not list((state / "pending").iterdir())


def test_persistent_staging_fsync_failure_never_completes(dirs, monkeypatch):
    staging, state = dirs
    real_fsync = mail_store.fsync_directory
    broken = {"on": False}

    real_rename = MailStore._rename

    def rename_and_break(store, temporary, final):
        real_rename(store, temporary, final)
        broken["on"] = True  # the staging disk fails from the rename on

    with MailStore(staging, state) as store:
        staging_fd = store.staging

        def staging_fails(target):
            if broken["on"] and target == staging_fd:
                raise OSError(5, "Input/output error")
            real_fsync(target)

        monkeypatch.setattr(MailStore, "_rename", rename_and_break)
        monkeypatch.setattr(mail_store, "fsync_directory", staging_fails)
        for _ in range(3):
            with pytest.raises(OSError):
                store.deliver(PDF, message_bytes=900, client_ip="127.0.0.1")
        assert len(list((state / "pending").glob("*.json"))) == 1
        assert len(list(staging.glob("mail-*.pdf"))) == 1  # renamed once, never twice
        assert not receipts(state) and not list((state / "digests").iterdir())
        broken["on"] = False
        resend = store.deliver(PDF, message_bytes=900, client_ip="127.0.0.1")
    assert resend.state == "duplicate"
    assert sorted(r["state"] for r in receipts(state)) == ["accepted", "duplicate"]


def test_failed_pending_cleanup_keeps_the_temporary_as_evidence(dirs, monkeypatch):
    staging, state = dirs
    with monkeypatch.context() as patch:
        crash_at(patch, "mail-after-pending")
        with MailStore(staging, state) as store, pytest.raises(Crash):
            store.deliver(PDF, message_bytes=900, client_ip="127.0.0.1")
    real_unlink = mail_store.os.unlink
    failed = []

    def unlink_fails_once(name, *args, **kwargs):
        if name.endswith(".json") and not failed:
            failed.append(name)
            raise OSError(5, "Input/output error")
        real_unlink(name, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(mail_store.os, "unlink", unlink_fails_once)
        with MailStore(staging, state) as store:
            (first,) = store.recovered
    assert failed and first.state == "interrupted"
    assert len(list((state / "pending").iterdir())) == 1
    assert [p.name for p in (staging / ".spcap-mail-private").iterdir()] == [
        temporary_name(first.id)
    ]
    with MailStore(staging, state) as store:
        (again,) = store.recovered
        resend = store.deliver(PDF, message_bytes=900, client_ip="127.0.0.1")
    assert again.state == "interrupted"
    assert not list((state / "pending").iterdir())
    assert resend.state == "accepted"
    assert [p.name for p in staging.glob("mail-*.pdf")] == [resend.staging_name]


def test_same_process_retry_after_digest_failure_is_a_duplicate(dirs, monkeypatch):
    staging, state = dirs
    real_publish = mail_store.publish
    failed = {"done": False}

    def publish(directory, name, value):
        if not failed["done"] and len(name) == 64:  # the digest marker
            failed["done"] = True
            raise CaptureError("no space left")
        real_publish(directory, name, value)

    monkeypatch.setattr(mail_store, "publish", publish)
    with MailStore(staging, state) as store:
        with pytest.raises(CaptureError):
            store.deliver(PDF, message_bytes=900, client_ip="127.0.0.1")
        (first,) = staging.glob("mail-*.pdf")
        first.unlink()  # the promoter already took it
        retry = store.deliver(PDF, message_bytes=900, client_ip="127.0.0.1")
    assert retry.state == "duplicate"
    assert not list(staging.glob("mail-*.pdf"))
    assert sorted(r["state"] for r in receipts(state)) == ["accepted", "duplicate"]


def test_names_share_the_mail_id():
    identifier = "ml-20261102T120000Z-0123456789abcdef"
    assert staging_name(identifier) == "mail-20261102T120000Z-0123456789abcdef.pdf"
    assert temporary_name(identifier) == ".spcap-mail-20261102T120000Z-0123456789abcdef"
