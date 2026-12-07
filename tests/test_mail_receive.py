"""Real smtplib sessions against the loopback receiver, then the promoter (#67)."""

import base64
import io
import smtplib
import time
from types import SimpleNamespace

import pikepdf
import pytest

from examples.make_sample import sample_bytes
from iceshelf_capture import inotify_linux
from iceshelf_capture import promote as promote_module
from iceshelf_capture.ingest import ingest_once
from iceshelf_capture.intake_store import list_intakes
from iceshelf_capture.mail_message import MessageLimits
from iceshelf_capture.promote import Promoter
from iceshelf_capture.publication import sha256
from tests.mail_helpers import (
    LOGIN,
    PDF,
    RECIPIENT,
    SENDER,
    client,
    message,
    pdf_message,
    receiver_config,
    running_receiver,
    send,
)
from tests.prerequisite_helpers import skip_or_fail


@pytest.fixture
def dirs(tmp_path):
    paths = SimpleNamespace(
        staging=tmp_path / "staging",
        spool=tmp_path / "spool",
        promoter=tmp_path / "promoter-state",
        mail=tmp_path / "mail-state",
        intake=tmp_path / "intake",
    )
    for path in vars(paths).values():
        path.mkdir()
    return paths


@pytest.fixture
def receiver(dirs, tls_material):
    with running_receiver(dirs.staging, dirs.mail, tls_material) as running:
        yield running


def stack_pdf(sheets: int = 20) -> bytes:
    """A duplex stack: every sheet contributes both sides of the synthetic sample."""
    with pikepdf.open(io.BytesIO(sample_bytes())) as sample, pikepdf.new() as stack:
        for _ in range(sheets):
            stack.pages.extend(sample.pages[:2])
        out = io.BytesIO()
        stack.save(out)
        return out.getvalue()


def test_accepted_pdf_reaches_staging_with_receipt(receiver):
    assert send(receiver, pdf_message()) == {}
    (receipt,) = receiver.receipts
    assert receipt.state == "accepted" and receipt.client_ip == "127.0.0.1"
    assert receiver.staged() == [receipt.staging_name]
    assert (receiver.staging / receipt.staging_name).read_bytes() == PDF
    assert receiver.stored_receipts() == [f"{receipt.id}.json"]


def assert_nothing_written(receiver):
    assert receiver.staged() == []
    assert receiver.stored_receipts() == []


def test_wrong_account_is_refused(receiver):
    with pytest.raises(smtplib.SMTPAuthenticationError):
        with client(receiver, login=(LOGIN[0], "wrong")):
            pass
    assert_nothing_written(receiver)


def test_login_without_tls_is_refused(receiver):
    plain = base64.b64encode(f"\0{LOGIN[0]}\0{LOGIN[1]}".encode()).decode()
    with client(receiver, tls=False, login=None) as session:
        assert "auth" not in session.esmtp_features
        code, _ = session.docmd("AUTH", f"PLAIN {plain}")
        assert code == 530
        code, _ = session.docmd("MAIL", f"FROM:<{SENDER}>")
        assert code == 530
    assert_nothing_written(receiver)


def test_mail_without_auth_after_tls_is_refused(receiver):
    with client(receiver, login=None) as session:
        with pytest.raises(smtplib.SMTPSenderRefused) as caught:
            session.sendmail(SENDER, [RECIPIENT], pdf_message())
        assert caught.value.smtp_code == 530
    assert_nothing_written(receiver)


def test_foreign_client_address_is_refused_before_the_greeting(dirs, tls_material, caplog):
    with running_receiver(
        dirs.staging, dirs.mail, tls_material, allowed=("192.0.2.10",)
    ) as running:
        with caplog.at_level("WARNING", logger="iceshelf_capture.mail"):
            with pytest.raises(smtplib.SMTPConnectError) as caught:
                smtplib.SMTP("127.0.0.1", running.port, timeout=10)
        assert caught.value.smtp_code == 554
        assert_nothing_written(running)
    # The operator sees which address arrived, e.g. a container gateway instead of the device.
    assert "refused: client address 127.0.0.1 not allowed" in caplog.text


def test_session_hooks_refuse_a_foreign_client_as_a_second_layer(receiver):
    import asyncio

    from iceshelf_capture.mail_receive import ScannerHandler

    handler = ScannerHandler(receiver.store, receiver_config(("192.0.2.10",)))
    session = SimpleNamespace(peer=("127.0.0.1", 40000), ssl={}, authenticated=True)
    envelope = SimpleNamespace(rcpt_tos=[RECIPIENT], original_content=pdf_message())
    server = SimpleNamespace(hostname="capture")
    for hook in (
        handler.handle_EHLO(server, session, envelope, "scanner", []),
        handler.handle_HELO(server, session, envelope, "scanner"),
        handler.handle_MAIL(server, session, envelope, SENDER, []),
        handler.handle_DATA(server, session, envelope),
    ):
        result = asyncio.run(hook)
        assert (result[0] if isinstance(result, list) else result).startswith("5")
    assert not handler.authenticate(server, session, envelope, "PLAIN", None).success
    assert_nothing_written(receiver)


@pytest.mark.parametrize(
    "recipients",
    [
        [RECIPIENT, "other@capture.example.test"],
        ["other@capture.example.test", RECIPIENT],
    ],
)
def test_any_refused_recipient_refuses_the_message(receiver, recipients):
    with pytest.raises(smtplib.SMTPDataError) as caught:
        send(receiver, pdf_message(), recipients)
    assert caught.value.smtp_code == 554
    assert_nothing_written(receiver)


def test_only_foreign_recipient_is_refused(receiver):
    with pytest.raises(smtplib.SMTPRecipientsRefused):
        send(receiver, pdf_message(), ["other@capture.example.test"])
    assert_nothing_written(receiver)


def test_oversized_message_is_refused_at_mail_from_and_during_data(dirs, tls_material):
    limits = MessageLimits(max_pdf_bytes=1000)
    big = pdf_message(b"%PDF-" + b"x" * (limits.max_message_bytes + 10))
    with running_receiver(dirs.staging, dirs.mail, tls_material, limits=limits) as running:
        with pytest.raises(smtplib.SMTPSenderRefused) as caught:
            send(running, big)  # smtplib declares SIZE, refused before DATA
        assert caught.value.smtp_code == 552
        with client(running) as session:
            session.mail(SENDER)  # no SIZE declared
            session.rcpt(RECIPIENT)
            code, _ = session.data(big)
            assert code == 552
        assert_nothing_written(running)


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        (message(("image/jpeg", b"\xff\xd8\xff", "scan.jpg")), "other_attachment"),
        (
            message(("application/pdf", PDF, "a.pdf"), ("application/pdf", PDF, "b.pdf")),
            "multiple_pdf",
        ),
        (message(), "no_pdf"),
        (message(("application/pdf", b"not a pdf", "scan.pdf")), "not_pdf"),
    ],
)
def test_content_rejection_is_permanent_with_text_free_receipt(receiver, raw, reason):
    with pytest.raises(smtplib.SMTPDataError) as caught:
        send(receiver, raw)
    assert caught.value.smtp_code == 554
    (receipt,) = receiver.receipts
    assert receipt.state == "rejected" and receipt.reason == reason
    assert receipt.sha256 is None and receipt.staging_name is None
    assert receiver.staged() == []
    stored = (receiver.state / "receipts" / f"{receipt.id}.json").read_bytes()
    assert b"Epson" not in stored and SENDER.encode() not in stored
    assert RECIPIENT.encode() not in stored


def test_storage_failure_answers_temporary_error(receiver, monkeypatch):
    from iceshelf_capture import mail_store

    def refuse(*_args, **_kwargs):
        raise OSError(18, "Invalid cross-device link")

    monkeypatch.setattr(mail_store.fs_linux, "rename_noreplace", refuse)
    with pytest.raises(smtplib.SMTPDataError) as caught:
        send(receiver, pdf_message())
    assert caught.value.smtp_code == 451
    assert_nothing_written(receiver)


@pytest.fixture
def clock(monkeypatch):
    now = 1000.0

    def advance(seconds):
        nonlocal now
        now += seconds

    monkeypatch.setattr(
        promote_module, "time", SimpleNamespace(monotonic=lambda: now, time_ns=time.time_ns)
    )
    return advance


def test_one_sheet_and_stack_jobs_reach_the_intake_store(receiver, dirs, clock):
    try:
        inotify_linux.open_event_reader(dirs.staging).close()
    except inotify_linux.InotifyUnavailable:
        skip_or_fail("Real inotify unavailable")
    one_sheet, stack = sample_bytes(), stack_pdf()
    with Promoter(dirs.staging, dirs.spool, dirs.promoter, quiet=0.2) as promoter:
        assert not promoter.round().quarantined
        send(receiver, pdf_message(one_sheet))
        send(receiver, pdf_message(stack))
        report = promoter.round()
        clock(promoter.quiet + 0.01)
        report = promoter.round()
    assert not report.quarantined
    promoted = {r.staging_name: r for r in report.promoted}
    accepted = {r.staging_name: r for r in receiver.receipts}
    assert set(promoted) == set(accepted) and len(promoted) == 2
    for name, receipt in accepted.items():
        assert promoted[name].sha256 == receipt.sha256
    assert sorted(r.page_count for r in report.promoted) == [3, 40]
    assert receiver.staged() == []
    intake = ingest_once(dirs.spool, dirs.intake, min_age=0)
    assert len(intake.secured) == 2
    stored = {f.sha256 for record in list_intakes(dirs.intake) for f in record.files}
    assert stored == {sha256(one_sheet), sha256(stack)}


def test_crash_after_rename_promotes_once_and_resend_is_a_duplicate(dirs, clock, monkeypatch):
    from iceshelf_capture import mail_store
    from iceshelf_capture.mail_store import MailStore

    class Crash(BaseException):
        pass

    def crash(name):
        if name == "mail-after-rename":
            raise Crash(name)

    try:
        inotify_linux.open_event_reader(dirs.staging).close()
    except inotify_linux.InotifyUnavailable:
        skip_or_fail("Real inotify unavailable")
    data = sample_bytes()
    with Promoter(dirs.staging, dirs.spool, dirs.promoter, quiet=0.2) as promoter:
        promoter.round()
        with monkeypatch.context() as patch:
            patch.setattr(mail_store, "fault_point", crash)
            with MailStore(dirs.staging, dirs.mail) as store, pytest.raises(Crash):
                store.deliver(data, message_bytes=1, client_ip="127.0.0.1")
        promoter.round()  # observes the rename; the quiet period starts here
        clock(promoter.quiet + 0.01)
        first = promoter.round()
        assert len(first.promoted) == 1 and not first.quarantined
        with MailStore(dirs.staging, dirs.mail) as store:
            (recovered,) = store.recovered
            assert recovered.state == "accepted" and recovered.recovered
            assert recovered.staging_name == first.promoted[0].staging_name
            resend = store.deliver(data, message_bytes=1, client_ip="127.0.0.1")
            assert resend.state == "duplicate" and resend.duplicate_of == recovered.id
        promoter.round()
        clock(promoter.quiet + 0.01)
        second = promoter.round()
        assert not second.promoted and not second.quarantined
    assert len(ingest_once(dirs.spool, dirs.intake, min_age=0).secured) == 1


def test_recipient_refused_by_the_protocol_also_refuses_the_message(receiver):
    with client(receiver) as session:
        session.mail(SENDER)
        assert session.rcpt(RECIPIENT)[0] == 250
        code, _ = session.docmd("RCPT", "TO:<other@capture.example.test> X-UNKNOWN=1")
        assert code in {501, 555}  # refused by aiosmtpd before the handler hook
        code, _ = session.data(pdf_message())
        assert code == 554
    assert_nothing_written(receiver)


def test_rcpt_before_mail_does_not_poison_the_transaction(receiver):
    with client(receiver) as session:
        assert session.docmd("RCPT", f"TO:<{RECIPIENT}>")[0] == 503
        session.mail(SENDER)
        assert session.rcpt(RECIPIENT)[0] == 250
        assert session.data(pdf_message())[0] == 250
    assert len(receiver.staged()) == 1


def test_stop_drains_the_running_handover_and_refuses_queued_ones(receiver):
    import threading

    from iceshelf_capture.errors import CaptureError
    from iceshelf_capture.mail_receive import ScannerHandler

    handler = ScannerHandler(receiver.store, receiver_config())
    handler.lock.acquire()  # a handover in progress
    closed = threading.Event()
    closer = threading.Thread(target=lambda: (handler.close(), closed.set()))
    closer.start()
    assert not closed.wait(0.2)  # close waits for the running handover
    handler.lock.release()
    assert closed.wait(5)
    closer.join()
    with pytest.raises(CaptureError):
        handler._handover(pdf_message(), "127.0.0.1")
    assert_nothing_written(receiver)


def test_library_logger_is_silenced(receiver, caplog):
    import logging

    secret = "Zm9vYmFyLXNlY3JldA"
    with caplog.at_level(logging.DEBUG):
        with client(receiver, login=None) as session:
            session.docmd(f"BOGUS {secret}")
            session.docmd("AUTH", f"PLAIN {secret}")
    assert logging.getLogger("mail.log").getEffectiveLevel() > logging.CRITICAL
    assert secret not in caplog.text
