"""Strict contracts of the file queue: device config, scan request, and result."""

import os
import re
import stat
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal

from pydantic import (
    AwareDatetime,
    Field,
    StringConstraints,
    ValidationError,
    field_validator,
    model_validator,
)

from iceshelf_capture import __version__, safe_validation
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.escl_protocol import A4_REGION, Client, ScanRegion
from iceshelf_capture.models import Record
from iceshelf_capture.models_escl import EsclReport

MAX_FILE_BYTES = 64 * 1024
READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
ALIAS_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,31}$"
SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
Alias = Annotated[str, StringConstraints(pattern=ALIAS_PATTERN)]
Resolution = Literal[100, 200, 300, 600]
ColorMode = Literal["grayscale", "rgb", "bw"]
Outcome = Literal["promoted", "quarantined", "no_document", "refused", "failed", "request_invalid"]


class AllowedOptions(Record):
    duplex: bool
    resolutions: tuple[Resolution, ...] = Field(min_length=1)
    colors: tuple[ColorMode, ...] = Field(min_length=1)


class RegionConfig(Record):
    """A scan region in 1/300 inch; bounds are those of ``escl_protocol.ScanRegion``."""

    width: int
    height: int
    x_offset: int = 0
    y_offset: int = 0

    @model_validator(mode="after")
    def _within_bounds(self) -> "RegionConfig":
        try:
            self.scan_region()
        except CaptureError as exc:
            raise ValueError(str(exc)) from None
        return self

    def scan_region(self) -> ScanRegion:
        return ScanRegion(
            width=self.width, height=self.height, x_offset=self.x_offset, y_offset=self.y_offset
        )


class Device(Record):
    url: str
    pin: str
    allowed: AllowedOptions
    # escl-devices/2 only; absent means A4 (2480 × 3508 in 1/300 in), #131.
    region: RegionConfig | None = None

    def scan_region(self) -> ScanRegion:
        return A4_REGION if self.region is None else self.region.scan_region()

    @field_validator("pin")
    @classmethod
    def _valid_endpoint(cls, pin: str, info) -> str:
        # Reuse the transport's own URL and pin validation (no connection is made).
        try:
            Client(info.data.get("url", ""), pin)
        except CaptureError as exc:
            raise ValueError(str(exc)) from None
        return pin


class DeviceConfig(Record):
    """``escl-devices/1`` (every device scans A4) or ``escl-devices/2`` (optional ``region``)."""

    schema_version: Literal["escl-devices/1", "escl-devices/2"]
    devices: dict[Alias, Device] = Field(min_length=1)

    @model_validator(mode="after")
    def _region_needs_version_2(self) -> "DeviceConfig":
        if self.schema_version == "escl-devices/1" and any(
            "region" in device.model_fields_set for device in self.devices.values()
        ):
            raise ValueError("region requires schema_version escl-devices/2")
        return self


class RequestOptions(Record):
    duplex: bool
    resolution: Resolution
    color: ColorMode


class ScanRequest(Record):
    schema_version: Literal["escl-request/1"]
    request_id: str
    device: Alias
    options: RequestOptions
    created_at: AwareDatetime

    @field_validator("request_id")
    @classmethod
    def _canonical_uuid(cls, value: str) -> str:
        try:
            canonical = str(uuid.UUID(value))
        except ValueError:
            raise ValueError("request_id must be a UUID") from None
        if canonical != value:
            raise ValueError("request_id must be a lowercase canonical UUID")
        return value


class QueueResult(Record):
    schema_version: Literal["escl-result/1"] = "escl-result/1"
    request_id: str
    device: str | None
    finished_at: str
    outcome: Outcome
    exit_code: int | None = None
    code: str | None = None
    message: str | None = None
    report: EsclReport | None = None
    # Persisted name: kept across the rename to iceshelf-capture (ADR 0006, decision 2).
    smartpaper_capture: str = __version__


def make_result(
    request_id: str,
    device: str | None,
    outcome: Outcome,
    *,
    exit_code: int | None = None,
    code: str | None = None,
    message: str | None = None,
    report: EsclReport | None = None,
) -> QueueResult:
    return QueueResult(
        request_id=request_id,
        device=device if device is not None and re.fullmatch(ALIAS_PATTERN, device) else None,
        finished_at=datetime.now(UTC).isoformat(timespec="seconds"),
        outcome=outcome,
        exit_code=exit_code,
        code=code,
        message=message,
        report=report,
    )


def read_bounded(path: Path | str, *, dir_fd: int | None = None) -> bytes:
    """Read a small regular file without following a final symlink or blocking on a FIFO."""
    try:
        descriptor = os.open(path, READ_FLAGS, dir_fd=dir_fd)
    except OSError as exc:
        raise CaptureError(f"Cannot open file without following links ({exc.strerror}).") from None
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise CaptureError("Not a regular file.")
        data = stream.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise CaptureError(f"File exceeds {MAX_FILE_BYTES} bytes.")
    return data


def describe(error: ValidationError) -> str:
    """Field paths and error types only; never echo submitted values or keys."""
    roots = {model.__name__: model for model in (DeviceConfig, ScanRequest)}
    return safe_validation.describe(error, roots.get(error.title))


def load_device_config(path: Path) -> DeviceConfig:
    try:
        return DeviceConfig.model_validate_json(read_bounded(path))
    except ValidationError as exc:
        raise CaptureError(f"Invalid device config: {describe(exc)}") from None


def check_allowed(request: ScanRequest, device: Device) -> str | None:
    options, allowed = request.options, device.allowed
    if options.duplex and not allowed.duplex:
        return "duplex is not allowed for this device"
    if options.resolution not in allowed.resolutions:
        return "resolution is not allowed for this device"
    if options.color not in allowed.colors:
        return "color mode is not allowed for this device"
    return None
