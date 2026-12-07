"""SMTP receiver for scan-to-email (#67); needs the optional `mail` extra (aiosmtpd).

Only the CLI command imports this module. Every session must come from an allowed client
address, upgrade with STARTTLS, and authenticate with the configured account before MAIL;
exactly one configured recipient is accepted. A 250 answer to DATA means the PDF is durable
in staging and its receipt is published.
"""

import asyncio
import hmac
import ipaddress
import logging
import ssl
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

from aiosmtpd.smtp import SMTP, AuthResult, LoginPassword

from iceshelf_capture.control_files import read_control_file
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.mail_message import MailRejected, MessageLimits, extract_pdf
from iceshelf_capture.mail_store import MailStore
from iceshelf_capture.models_mail import MailReceipt

log = logging.getLogger("iceshelf_capture.mail")
MAX_ACCOUNT_FILE_BYTES = 4096
ADDRESS = ipaddress.IPv4Address | ipaddress.IPv6Address


@dataclass(frozen=True)
class Account:
    login: bytes
    password: bytes = field(repr=False)


def load_account(path: Path) -> Account:
    """Read `login:password` (one line) from a secret file; no other format is accepted."""
    try:
        data = read_control_file(path, MAX_ACCOUNT_FILE_BYTES)
    except OSError:
        raise CaptureError("Cannot read the mail account file.") from None
    if len(data) > MAX_ACCOUNT_FILE_BYTES:
        raise CaptureError("The mail account file is too large.")
    text = data.removesuffix(b"\n").removesuffix(b"\r")
    login, separator, password = text.partition(b":")
    if not separator or not login or not password or b"\n" in text:
        raise CaptureError("The mail account file must hold one line `login:password`.")
    return Account(login, password)


def parse_listen(value: str) -> tuple[str, int]:
    host, separator, port = value.rpartition(":")
    host = host.removeprefix("[").removesuffix("]")
    if not separator or not host or not port.isdigit() or int(port) > 65535:
        raise CaptureError("--listen must be HOST:PORT (port 0 picks a free port).")
    return host, int(port)


def tls_context(certificate: Path, key: Path) -> ssl.SSLContext:
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    try:
        context.load_cert_chain(certificate, key)
    except (OSError, ssl.SSLError):
        raise CaptureError("Cannot load the TLS certificate and key.") from None
    return context


def _peer_address(session) -> ADDRESS | None:
    try:
        address = ipaddress.ip_address(session.peer[0])
    except (TypeError, ValueError, IndexError):
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


@dataclass
class ReceiverConfig:
    allowed_clients: frozenset[ADDRESS]
    recipient: str
    account: Account
    limits: MessageLimits = field(default_factory=MessageLimits)


class ScannerHandler:
    """aiosmtpd handler hooks; refusals carry fixed texts, never client input."""

    def __init__(
        self,
        store: MailStore,
        config: ReceiverConfig,
        on_receipt: Callable[[MailReceipt], None] | None = None,
    ):
        self.store, self.config = store, config
        self.on_receipt = on_receipt
        self.lock = threading.Lock()  # one handover at a time
        self.closed = False

    def close(self) -> None:
        """Wait for a running handover and refuse queued ones, so the store can close."""
        with self.lock:
            self.closed = True

    def allowed(self, session) -> bool:
        return _peer_address(session) in self.config.allowed_clients

    def authenticate(self, server, session, envelope, mechanism, auth_data) -> AuthResult:
        account = self.config.account
        if not (self.allowed(session) and session.ssl and isinstance(auth_data, LoginPassword)):
            log.warning("refused: authentication outside an allowed TLS session")
            return AuthResult(success=False, handled=False)
        login_ok = hmac.compare_digest(auth_data.login, account.login)
        password_ok = hmac.compare_digest(auth_data.password, account.password)
        if not (login_ok and password_ok):
            log.warning("refused: authentication failed")
            return AuthResult(success=False, handled=False)
        return AuthResult(success=True)

    async def handle_EHLO(self, server, session, envelope, hostname, responses):
        if not self.allowed(session):
            log.warning("refused: client address not allowed")
            return ["554 5.7.1 Client not allowed"]
        session.host_name = hostname
        return responses

    async def handle_HELO(self, server, session, envelope, hostname):
        if not self.allowed(session):
            log.warning("refused: client address not allowed")
            return "554 5.7.1 Client not allowed"
        session.host_name = hostname
        return f"250 {server.hostname}"

    async def handle_MAIL(self, server, session, envelope, address, options):
        if not (self.allowed(session) and session.authenticated):
            return "530 5.7.0 Authentication required"
        envelope.mail_from = address
        envelope.mail_options.extend(options)
        # A transaction starts here; RCPT attempts before MAIL do not belong to it.
        envelope.iceshelf_capture_rcpt_attempts = 0
        envelope.iceshelf_capture_refused = False
        return "250 OK"

    async def handle_RCPT(self, server, session, envelope, address, options):
        if envelope.rcpt_tos or address.casefold() != self.config.recipient.casefold():
            # Any refused recipient also refuses the message, so a partial delivery is
            # impossible.
            envelope.iceshelf_capture_refused = True
            log.warning("refused: recipient not accepted")
            return "550 5.1.1 Recipient not accepted"
        envelope.rcpt_tos.append(address)
        envelope.rcpt_options.extend(options)
        return "250 OK"

    async def handle_DATA(self, server, session, envelope):
        if not (self.allowed(session) and session.authenticated and session.ssl):
            return "530 5.7.0 Authentication required"
        attempts = getattr(envelope, "iceshelf_capture_rcpt_attempts", 0)
        if (
            getattr(envelope, "iceshelf_capture_refused", False)
            or attempts != 1
            or len(envelope.rcpt_tos) != 1
        ):
            return "554 5.5.3 Exactly one accepted recipient is required"
        raw = envelope.original_content or b""
        client_ip = str(_peer_address(session))
        try:
            receipt = await asyncio.to_thread(self._handover, raw, client_ip)
        except (CaptureError, OSError) as exc:
            log.warning("deferred: handover failed (%s)", type(exc).__name__)
            return "451 4.3.0 Message not stored; try again later"
        if self.on_receipt is not None:
            self.on_receipt(receipt)
        if receipt.state == "rejected":
            log.warning("rejected %s: %s, %d bytes", receipt.id, receipt.reason, len(raw))
            return "554 5.6.0 Exactly one application/pdf attachment is required"
        log.info("%s %s: sha256 %s, %d bytes", receipt.state, receipt.id, receipt.sha256, len(raw))
        return "250 OK"

    def _handover(self, raw: bytes, client_ip: str) -> MailReceipt:
        with self.lock:
            if self.closed:
                raise CaptureError("The receiver is stopping.")
            try:
                pdf = extract_pdf(raw, self.config.limits)
            except MailRejected as exc:
                return self.store.reject(exc.reason, message_bytes=len(raw), client_ip=client_ip)
            return self.store.deliver(pdf, message_bytes=len(raw), client_ip=client_ip)

    async def handle_exception(self, error):
        log.error("session error: %s", type(error).__name__)
        return "451 4.3.0 Internal error"


class ScannerSMTP(SMTP):
    """Refuse a foreign client before the greeting, STARTTLS, or any other command."""

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        if self.transport is None and self._original_transport is None:
            peer = SimpleNamespace(peer=transport.get_extra_info("peername"))
            if not self.event_handler.allowed(peer):
                # The seen address is logged: behind a container port mapping it can be a
                # gateway instead of the device, which the deployment must rule out.
                log.warning("refused: client address %s not allowed", _peer_address(peer))
                self._refused = True
                transport.write(b"554 5.7.1 Client not allowed\r\n")  # type: ignore[attr-defined]
                transport.close()
                return
        super().connection_made(transport)

    async def smtp_RCPT(self, arg: str | None) -> None:
        # Count every RCPT, including ones aiosmtpd refuses before the handler hook (syntax,
        # unsupported parameters), so any refused recipient refuses the whole message.
        if self.envelope is not None:
            self.envelope.iceshelf_capture_rcpt_attempts = (
                getattr(self.envelope, "iceshelf_capture_rcpt_attempts", 0) + 1
            )
        await super().smtp_RCPT(arg)

    def connection_lost(self, error: Exception | None) -> None:
        if getattr(self, "_refused", False):
            return
        super().connection_lost(error)

    def data_received(self, data: bytes) -> None:
        if not getattr(self, "_refused", False):
            super().data_received(data)

    def eof_received(self) -> bool | None:
        if getattr(self, "_refused", False):
            return None
        return super().eof_received()


class MailServer:
    """Run the SMTP listener on its own event loop thread until stop()."""

    def __init__(self, handler: ScannerHandler, host: str, port: int, context: ssl.SSLContext):
        self.handler, self.host, self.port, self.context = handler, host, port, context
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.server: asyncio.Server | None = None

    def _protocol(self) -> SMTP:
        return ScannerSMTP(
            self.handler,
            data_size_limit=self.handler.config.limits.max_message_bytes,
            tls_context=self.context,
            require_starttls=True,
            auth_required=True,
            auth_require_tls=True,
            authenticator=self.handler.authenticate,
            command_call_limit={"AUTH": 3, "RCPT": 4, "MAIL": 4, "DATA": 2},
            timeout=120,
            loop=self.loop,
        )

    def start(self) -> tuple[str, int]:
        # aiosmtpd logs DATA lines, AUTH exchanges, and client command text; silence it
        # completely. The handler logs its own fixed reasons.
        logging.getLogger("mail.log").setLevel(logging.CRITICAL + 1)
        self.thread.start()
        future = asyncio.run_coroutine_threadsafe(
            self.loop.create_server(self._protocol, self.host, self.port), self.loop
        )
        try:
            self.server = future.result(timeout=10)
        except OSError:
            self.stop()
            raise CaptureError("Cannot listen on the configured address.") from None
        return self.server.sockets[0].getsockname()[:2]

    async def _close(self, server: asyncio.Server) -> None:
        server.close()  # asyncio servers are not thread-safe: close on the loop thread
        try:
            await asyncio.wait_for(server.wait_closed(), timeout=5)
        except TimeoutError:
            log.warning("stopped with an open client connection")

    def stop(self) -> None:
        if self.server is not None:
            server, self.server = self.server, None
            asyncio.run_coroutine_threadsafe(self._close(server), self.loop).result(10)
        self.handler.close()  # drain before the caller releases the store
        if self.thread.is_alive():
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.thread.join(10)
        if not self.loop.is_closed() and not self.loop.is_running():
            self.loop.close()


def parse_clients(values: list[str]) -> frozenset[ADDRESS]:
    try:
        return frozenset(ipaddress.ip_address(value) for value in values)
    except ValueError:
        raise CaptureError("--allow-client must be an IP address.") from None


def serve(
    staging: Path,
    state: Path,
    *,
    listen: str,
    certificate: Path,
    key: Path,
    config: ReceiverConfig,
    stop: threading.Event,
    on_receipt: Callable[[MailReceipt], None] | None = None,
    on_ready: Callable[[tuple[str, int], list[MailReceipt]], None] | None = None,
) -> None:
    host, port = parse_listen(listen)
    context = tls_context(certificate, key)
    with MailStore(staging, state) as store:
        server = MailServer(ScannerHandler(store, config, on_receipt), host, port, context)
        address = server.start()
        try:
            if on_ready is not None:
                on_ready(address, store.recovered)
            stop.wait()
        finally:
            server.stop()
