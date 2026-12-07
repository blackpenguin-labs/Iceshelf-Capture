"""Versioned contracts for folder/spool intake: intake/1, intake-record/1, intake-ack/1, reports."""

import re
from typing import Annotated, Literal

from pydantic import AfterValidator, Field, StringConstraints, model_validator

from iceshelf_capture.journal import Sha256
from iceshelf_capture.models import Record

MARKER_NAME = "intake.json"
ACKNOWLEDGED_DIR = "acknowledged"
MAX_NAME_BYTES = 255
# Producers write under these names and rename when done; they are never deliveries.
IN_PROGRESS_SUFFIXES = (".part", ".partial", ".tmp", ".crdownload", "~")

MediaType = Literal[
    "application/pdf", "image/tiff", "image/jpeg", "image/png", "application/octet-stream"
]
WaitingReason = Literal["incomplete", "in_progress", "settling", "unstable", "vanished"]
BlockedReason = Literal[
    "unsafe_entry",
    "invalid_name",
    "invalid_manifest",
    "unexpected_entry",
    "manifest_mismatch",
    "too_large",
    "ack_conflict",
    "unreadable",
]
IntakeId = Annotated[str, StringConstraints(pattern=r"^in-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{16}$")]
INTAKE_ID_PATTERN = re.compile(r"in-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{16}")
Timestamp = Annotated[
    str, StringConstraints(pattern=r"^[0-9]{4}(-[0-9]{2}){2}T([0-9]{2}:){2}[0-9]{2}Z$")
]


def is_in_progress_name(name: str) -> bool:
    return name.startswith(".") or name.endswith(IN_PROGRESS_SUFFIXES)


def is_valid_utf8_name(name: str) -> bool:
    """A single path component of at most 255 UTF-8 bytes (callers apply further rules)."""
    try:
        encoded = name.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return (
        0 < len(encoded) <= MAX_NAME_BYTES and "/" not in name and "\0" not in name
    ) and name not in {".", ".."}


def _plain_name(name: str) -> str:
    if not is_valid_utf8_name(name):
        raise ValueError("not a plain file name")
    return name


PlainName = Annotated[str, AfterValidator(_plain_name)]


def _manifest_name(name: str) -> str:
    if name == MARKER_NAME or is_in_progress_name(name):
        raise ValueError("reserved or in-progress file name")
    return _plain_name(name)


ManifestName = Annotated[str, AfterValidator(_manifest_name)]


class ManifestFile(Record):
    name: ManifestName
    size_bytes: int | None = Field(default=None, ge=0)
    sha256: Sha256 | None = None


class IntakeManifest(Record):
    """intake/1: the ordered batch manifest a producer writes last. The count limit is applied
    by intake (reason too_large), not here, so an oversized batch is not an invalid manifest."""

    schema_version: Literal["intake/1"] = "intake/1"
    files: tuple[ManifestFile, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_names(self) -> "IntakeManifest":
        names = [item.name for item in self.files]
        if len(set(names)) != len(names):
            raise ValueError("duplicate file name")
        return self


class IntakeFile(Record):
    position: int = Field(ge=1)
    name: PlainName
    sha256: Sha256
    size_bytes: int = Field(ge=0)
    media_type: MediaType


class IntakeRecord(Record):
    """intake-record/1: existence of this file is the durable-intake boundary."""

    schema_version: Literal["intake-record/1"] = "intake-record/1"
    intake_id: IntakeId
    kind: Literal["single", "batch"]
    spool_name: PlainName
    marker_sha256: Sha256 | None = None
    files: tuple[IntakeFile, ...] = Field(min_length=1)
    secured_at: Timestamp
    # Persisted name: kept across the rename to iceshelf-capture (ADR 0006, decision 2).
    smartpaper_capture: str = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def _consistent(self) -> "IntakeRecord":
        if tuple(item.position for item in self.files) != tuple(range(1, len(self.files) + 1)):
            raise ValueError("positions must be consecutive from 1")
        if len({item.name for item in self.files}) != len(self.files):
            raise ValueError("duplicate file name")
        single = self.kind == "single"
        if single != (self.marker_sha256 is None) or (single and len(self.files) != 1):
            raise ValueError("kind does not match marker or file count")
        return self


class IntakeAck(Record):
    """intake-ack/1: the source was moved to acknowledged/<intake-id> after durable intake."""

    schema_version: Literal["intake-ack/1"] = "intake-ack/1"
    intake_id: IntakeId
    acknowledged_at: Timestamp
    location: str = Field(pattern=r"^acknowledged/in-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{16}$")

    @model_validator(mode="after")
    def _location_matches(self) -> "IntakeAck":
        if self.location != f"{ACKNOWLEDGED_DIR}/{self.intake_id}":
            raise ValueError("location does not match the intake id")
        return self


class IntakeStatus(Record):
    """One intake as listed from the store: secured, or secured and acknowledged."""

    intake_id: IntakeId
    state: Literal["secured", "acknowledged"]
    kind: Literal["single", "batch"]
    spool_name: str
    secured_at: Timestamp
    acknowledged_at: Timestamp | None
    files: tuple[IntakeFile, ...]


class IntakeEvent(Record):
    intake_id: IntakeId
    source: str


class WaitingEntry(Record):
    source: str
    reason: WaitingReason


class BlockedEntry(Record):
    source: str
    reason: BlockedReason


class IngestReport(Record):
    """Result of one reconciliation round. Reasons are fixed codes, never exception text."""

    secured: tuple[IntakeEvent, ...] = ()
    acknowledged: tuple[IntakeEvent, ...] = ()
    waiting: tuple[WaitingEntry, ...] = ()
    blocked: tuple[BlockedEntry, ...] = ()
    unacknowledged: tuple[IntakeId, ...] = ()
