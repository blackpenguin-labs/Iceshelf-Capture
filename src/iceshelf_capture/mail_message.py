"""Bounded parsing of one scanner message: exactly one application/pdf attachment.

Standard library only. The message size is capped by the SMTP layer before this runs;
the raw pre-scan below bounds MIME nesting before the recursive parser sees the bytes.
"""

import email.feedparser
import email.policy
import math
import re
from dataclasses import dataclass
from email.message import Message

from iceshelf_capture.models_mail import MailRejectReason

MIB = 1024 * 1024
# The device offers a maximum attachment size of 30 MB; 30 MiB covers either reading.
DEFAULT_MAX_PDF_BYTES = 30 * MIB
# Headers, the text body, and MIME framing around the encoded attachment.
MESSAGE_OVERHEAD_BYTES = 1 * MIB
BODY_TYPES = frozenset({"text/plain", "text/html"})
ENCRYPTED_TYPES = frozenset(
    {
        "multipart/encrypted",
        "application/pkcs7-mime",
        "application/x-pkcs7-mime",
        "application/pgp-encrypted",
    }
)
_MULTIPART = re.compile(rb"content-type\s*:\s*multipart/", re.IGNORECASE)
_EXTENDED_BOUNDARY = re.compile(rb"boundary\s*\*", re.IGNORECASE)
_BARE_CR = re.compile(rb"\r(?!\n)")
# Lines of a base64 attachment at the limit plus room for headers and a text body.
EXTRA_LINES = 16384
_BOUNDARY = re.compile(rb'boundary\s*=\s*(?:"([^"\r\n]{1,200})"|([^\s;"]{1,200}))', re.IGNORECASE)


class MailRejected(Exception):
    """Permanent content rejection; the reason is a fixed code, never message text."""

    def __init__(self, reason: MailRejectReason):
        super().__init__(reason)
        self.reason: MailRejectReason = reason


@dataclass(frozen=True)
class MessageLimits:
    max_pdf_bytes: int = DEFAULT_MAX_PDF_BYTES
    max_depth: int = 4
    max_parts: int = 16
    max_headers: int = 64
    max_header_bytes: int = 64 * 1024

    def __post_init__(self):
        values = (
            self.max_pdf_bytes,
            self.max_depth,
            self.max_parts,
            self.max_headers,
            self.max_header_bytes,
        )
        if any(type(value) is not int or value < 1 for value in values):
            raise ValueError("Message limits must be positive integers.")

    @property
    def max_lines(self) -> int:
        """The parser keeps one object per line, so the line count bounds its memory."""
        return math.ceil(self.max_pdf_bytes / 57) + EXTRA_LINES

    @property
    def max_message_bytes(self) -> int:
        """SMTP size for a base64 attachment of max_pdf_bytes in 76-character lines."""
        return math.ceil(self.max_pdf_bytes / 57) * 78 + MESSAGE_OVERHEAD_BYTES


def _header_block(raw: bytes) -> bytes:
    for separator in (b"\r\n\r\n", b"\n\n"):
        end = raw.find(separator)
        if end >= 0:
            return raw[:end]
    return raw


def _prescan(raw: bytes, limits: MessageLimits) -> None:
    """Bound what the recursive parser will allocate before it sees the bytes.

    The parser builds an object per part and a tuple per header line, so the part count
    (delimiter lines of every declared boundary) and each part's header block are checked
    on the raw bytes first. This is an early exit only; `_parse` enforces the budgets.
    """
    if len(raw) > limits.max_message_bytes:
        raise MailRejected("limits")
    if len(_header_block(raw)) > limits.max_header_bytes:
        raise MailRejected("limits")
    if raw.count(b"\n") > limits.max_lines:
        raise MailRejected("limits")
    # The regex checks below must see the lines the parser sees; it also splits on a lone CR.
    if _BARE_CR.search(raw) or _EXTENDED_BOUNDARY.search(raw):
        raise MailRejected("malformed")
    # Each nested multipart needs its own Content-Type line; this bounds recursion.
    if len(_MULTIPART.findall(raw)) > limits.max_parts:
        raise MailRejected("limits")
    boundaries = {quoted or bare for quoted, bare in _BOUNDARY.findall(raw)}
    if len(boundaries) > limits.max_parts:
        raise MailRejected("limits")
    delimiters = 0
    for boundary in boundaries:
        pattern = re.compile(rb"(?:\A|\n)--" + re.escape(boundary) + rb"(--)?[ \t]*\r?\n")
        for match in pattern.finditer(raw):
            delimiters += 1
            if delimiters > 2 * limits.max_parts:
                raise MailRejected("limits")
            if match.group(1) is not None:
                continue  # closing delimiter: no part, no headers follow
            segment = raw[match.end() : match.end() + limits.max_header_bytes + 4]
            if segment.startswith((b"\r\n", b"\n")):
                continue  # a part without headers
            if len(_header_block(segment)) > limits.max_header_bytes:
                raise MailRejected("limits")


def _parse(raw: bytes, limits: MessageLimits) -> Message:
    """Parse with a message factory that enforces the part and header budgets itself.

    The raw pre-scan is a cheap early exit; these counters bound the parser's allocations
    even where the pre-scan and the parser read the bytes differently.
    """
    created = [0]

    class Bounded(Message):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            created[0] += 1
            if created[0] > limits.max_parts:
                raise MailRejected("limits")
            self._iceshelf_capture_header_bytes = 0

        def set_raw(self, name, value):
            self._iceshelf_capture_header_bytes += len(name) + len(value)
            if (
                len(self._headers) >= limits.max_headers
                or self._iceshelf_capture_header_bytes > limits.max_header_bytes
            ):
                raise MailRejected("limits")
            super().set_raw(name, value)

    parser = email.feedparser.BytesFeedParser(Bounded, policy=email.policy.compat32)
    created[0] = 0  # the constructor probes the factory once
    parser.feed(raw)
    return parser.close()


def _check_headers(part: Message, limits: MessageLimits) -> None:
    items = part.items()
    if len(items) > limits.max_headers:
        raise MailRejected("limits")
    if sum(len(name) + len(str(value)) for name, value in items) > limits.max_header_bytes:
        raise MailRejected("limits")


def _leaves(part: Message, depth: int, limits: MessageLimits, seen: list[int]) -> list[Message]:
    seen[0] += 1
    if depth > limits.max_depth or seen[0] > limits.max_parts:
        raise MailRejected("limits")
    _check_headers(part, limits)
    content_type = part.get_content_type()
    if content_type in ENCRYPTED_TYPES:
        raise MailRejected("encrypted")
    if part.get_content_maintype() == "message" or not part.is_multipart():
        # An attached message is an attachment of its own, never a transparent container.
        return [part]
    if part.defects:
        raise MailRejected("malformed")
    children = part.get_payload()
    if not isinstance(children, list) or not children:
        raise MailRejected("malformed")
    leaves = []
    for child in children:
        if not isinstance(child, Message):
            raise MailRejected("malformed")
        leaves.extend(_leaves(child, depth + 1, limits, seen))
    return leaves


def _is_body(part: Message) -> bool:
    return part.get_content_type() in BODY_TYPES and part.get_content_disposition() in (
        None,
        "inline",
    )


def extract_pdf(raw: bytes, limits: MessageLimits | None = None) -> bytes:
    """Return the decoded PDF of a well-formed message, or raise MailRejected."""
    limits = MessageLimits() if limits is None else limits
    _prescan(raw, limits)
    try:
        message = _parse(raw, limits)
        leaves = _leaves(message, 0, limits, [0])
    except RecursionError:
        raise MailRejected("limits") from None
    pdfs = [leaf for leaf in leaves if leaf.get_content_type() == "application/pdf"]
    others = [leaf for leaf in leaves if leaf not in pdfs and not _is_body(leaf)]
    if others:
        raise MailRejected("other_attachment")
    if not pdfs:
        raise MailRejected("no_pdf")
    if len(pdfs) > 1:
        raise MailRejected("multiple_pdf")
    (part,) = pdfs
    if (part.get("Content-Transfer-Encoding") or "7bit").strip().lower() not in {
        "base64",
        "quoted-printable",
        "7bit",
        "8bit",
        "binary",
    }:
        raise MailRejected("malformed")
    data = part.get_payload(decode=True)
    if part.defects or not isinstance(data, bytes):
        raise MailRejected("malformed")
    if len(data) > limits.max_pdf_bytes:
        raise MailRejected("pdf_too_large")
    if not data.startswith(b"%PDF-"):
        raise MailRejected("not_pdf")
    return data
