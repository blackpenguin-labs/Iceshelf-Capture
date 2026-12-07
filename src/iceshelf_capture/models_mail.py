"""Text-free receipts of the scan-to-email receiver (mail-receipt/1)."""

import ipaddress
from typing import Annotated, Literal

from pydantic import AfterValidator, Field, StringConstraints

from iceshelf_capture.journal import Sha256
from iceshelf_capture.models import Record

MailId = Annotated[str, StringConstraints(pattern=r"^ml-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{16}$")]
# Content rejections answered with a permanent SMTP error (554). Envelope and session
# refusals (client IP, TLS, AUTH, recipients, size) are answered before DATA is parsed
# and write no receipt.
MailRejectReason = Literal[
    "malformed",
    "limits",
    "no_pdf",
    "multiple_pdf",
    "other_attachment",
    "encrypted",
    "not_pdf",
    "pdf_too_large",
]


def _canonical_ip(value: str) -> str:
    return str(ipaddress.ip_address(value))


ClientIp = Annotated[str, AfterValidator(_canonical_ip)]


class MailReceipt(Record):
    """One receipt per authenticated message; never headers, addresses, or body text."""

    schema_version: Literal["mail-receipt/1"] = "mail-receipt/1"
    id: MailId
    state: Literal["accepted", "duplicate", "rejected", "interrupted"]
    reason: MailRejectReason | None = None
    client_ip: ClientIp
    message_bytes: int = Field(ge=0)
    pdf_bytes: int | None = Field(default=None, ge=1)
    sha256: Sha256 | None = None
    staging_name: str | None = None
    duplicate_of: MailId | None = None
    # True when startup recovery, not the delivering session, published the receipt.
    recovered: bool = False
