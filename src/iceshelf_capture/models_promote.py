"""Append-only scanner promotion receipts and reconciliation reports."""

from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from iceshelf_capture.errors import IsolationCode
from iceshelf_capture.intake_snapshot import Identity
from iceshelf_capture.journal import Sha256
from iceshelf_capture.models import Record

PromoteId = Annotated[str, StringConstraints(pattern=r"^pr-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{16}$")]
QuarantineReason = Literal[
    "unobserved_close",
    "unstable",
    "invalid_name",
    "future_mtime",
    "empty",
    "too_large",
    "inspect_failed",
    "interrupted",
    "unrecorded",
    "job_not_completed",
    "adf_fault",
    "image_count_mismatch",
    "document_count",
    "transport_error",
    "handover_failed",
]


class PromoteReceipt(Record):
    schema_version: Literal["promote-receipt/1", "promote-receipt/2"] = "promote-receipt/2"
    id: PromoteId
    staging_name: str
    # Raw name is retained for lossless recovery and invalid UTF-8 diagnostics.
    staging_name_hex: str = Field(pattern=r"^(?:[0-9a-f]{2})+$")
    identity: Identity
    sha256: Sha256 | None = None
    size_bytes: int = Field(ge=0)
    page_count: int | None = Field(default=None, ge=1)
    state: Literal["promoting", "promoted", "quarantined"]
    reason: QuarantineReason | None = None
    error_code: IsolationCode | None = None
    location: str | None = None
    stayed_in_staging: bool = False


class PromoteReport(Record):
    promoted: tuple[PromoteReceipt, ...] = ()
    quarantined: tuple[PromoteReceipt, ...] = ()
    blocked: tuple[str, ...] = ()
    waiting: tuple[str, ...] = ()
    withdrawn: int = Field(default=0, ge=0)
