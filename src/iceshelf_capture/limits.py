"""Immutable resource limits for isolated native work (ADR 0002 initial defaults)."""

from dataclasses import dataclass
from typing import Literal

IsolationMode = Literal["strict", "limits-only"]

MiB = 1024 * 1024


@dataclass(frozen=True)
class WorkerLimits:
    cpu_seconds_soft: int = 30
    cpu_seconds_hard: int = 31
    wall_seconds_per_child: float = 60.0
    wall_seconds_per_apply: float = 180.0
    address_space_bytes: int = 1024 * MiB
    file_size_bytes: int = 256 * MiB
    open_files: int = 64
    request_bytes: int = 8 * MiB
    response_bytes: int = 8 * MiB
    stderr_bytes: int = 16 * 1024


DEFAULT_LIMITS = WorkerLimits()

# Raster limits from ADR 0002; the parent plans recognition jobs with them, the child enforces.
MAX_DPI = 300.0
MAX_SIDE_PX = 16384
MAX_PAGE_PIXELS = 50_000_000
MAX_JOB_PIXELS = 200_000_000
DEFAULT_MODE: IsolationMode = "strict"
