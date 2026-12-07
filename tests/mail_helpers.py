"""Synthetic scanner messages, a loopback receiver, and an smtplib client for #67 tests."""

import email.policy
import hashlib
import smtplib
import ssl
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from email.message import EmailMessage
from pathlib import Path

from iceshelf_capture.mail_message import MessageLimits
from iceshelf_capture.mail_receive import (
    Account,
    MailServer,
    ReceiverConfig,
    ScannerHandler,
    parse_clients,
    tls_context,
)
from iceshelf_capture.mail_store import MailStore
from iceshelf_capture.models_mail import MailReceipt

RECIPIENT = "scans@capture.example.test"
SENDER = "es-c380w@capture.example.test"
LOGIN = ("scanner", "synthetic-secret")
PDF = b"%PDF-1.4\n% synthetic mail fixture\n%%EOF\n"


def message(*attachments: tuple[str, bytes, str], body: str | None = "Synthetic scan.") -> bytes:
    """A scanner-like message: text body plus the given (type, bytes, filename) parts."""
    mail = EmailMessage()
    mail["From"] = SENDER
    mail["To"] = RECIPIENT
    mail["Subject"] = "Email from Epson ES-C380W"
    if body is not None:
        mail.set_content(body)
    for content_type, data, filename in attachments:
        maintype, subtype = content_type.split("/")
        mail.add_attachment(data, maintype=maintype, subtype=subtype, filename=filename)
    if mail.is_multipart():
        # The email package draws a random boundary; parametrized test ids are built from
        # these bytes and must be identical in every pytest-xdist worker. Derive it from the
        # content, so a nested message never shares its boundary with the outer one.
        seed = hashlib.sha256(repr((attachments, body)).encode()).hexdigest()[:24]
        mail.set_boundary(f"iceshelf-capture-{seed}")
    return mail.as_bytes(policy=email.policy.SMTP)


def pdf_message(data: bytes = PDF) -> bytes:
    return message(("application/pdf", data, "scan.pdf"))


@dataclass
class Receiver:
    port: int
    staging: Path
    state: Path
    cafile: Path
    store: MailStore
    receipts: list[MailReceipt] = field(default_factory=list)

    def staged(self) -> list[str]:
        return sorted(p.name for p in self.staging.iterdir() if not p.name.startswith("."))

    def stored_receipts(self) -> list[str]:
        return sorted(p.name for p in (self.state / "receipts").iterdir())


def receiver_config(
    allowed: tuple[str, ...] = ("127.0.0.1",), limits: MessageLimits | None = None
) -> ReceiverConfig:
    return ReceiverConfig(
        allowed_clients=parse_clients(list(allowed)),
        recipient=RECIPIENT,
        account=Account(LOGIN[0].encode(), LOGIN[1].encode()),
        limits=MessageLimits() if limits is None else limits,
    )


@contextmanager
def running_receiver(
    staging: Path,
    state: Path,
    tls,
    *,
    allowed: tuple[str, ...] = ("127.0.0.1",),
    limits: MessageLimits | None = None,
) -> Iterator[Receiver]:
    config = receiver_config(allowed, limits)
    with MailStore(staging, state) as store:
        receipts: list[MailReceipt] = []
        handler = ScannerHandler(store, config, receipts.append)
        server = MailServer(handler, "127.0.0.1", 0, tls_context(tls.cert_path, tls.key_path))
        _, port = server.start()
        try:
            yield Receiver(port, staging, state, tls.cert_path, store, receipts)
        finally:
            server.stop()


@contextmanager
def client(receiver: Receiver, *, tls: bool = True, login: tuple[str, str] | None = LOGIN):
    with smtplib.SMTP("127.0.0.1", receiver.port, timeout=10) as session:
        session.ehlo()
        if tls:
            session.starttls(context=ssl.create_default_context(cafile=receiver.cafile))
            session.ehlo()
        if login is not None:
            session.login(*login)
        yield session


def send(receiver: Receiver, raw: bytes, recipients: list[str] | None = None) -> dict:
    with client(receiver) as session:
        return session.sendmail(SENDER, recipients or [RECIPIENT], raw)
