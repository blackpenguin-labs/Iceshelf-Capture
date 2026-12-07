"""Versioned readiness report (``readiness/1``) of the conditions Capture owns (#25).

Capture reports only its own part of an installation's readiness: strict isolation proven by
one real worker job, the native engines that job used, and writable storage with the free
space a caller requires. Queue and lease health, policy availability, and publication health
belong to the host, which combines this report with its own checks (ADR 0003). A report holds
no path, secret, or document content. A check names a requested OCR language or directory by
its 1-based number in the request, never by its value; only the Tesseract identity of a
successful run lists the languages it loaded with their data hashes, as recognition evidence does.

The supported names are ``Readiness``, ``ReadinessCheck``, ``CheckName``, ``ReadinessReason``,
``READINESS_CHECKS``, and ``READINESS_REASONS``; the probe models below are the internal
``worker/1`` wire shape of the readiness job.
"""

from collections.abc import Mapping
from types import MappingProxyType
from typing import Annotated, Literal, NamedTuple

from pydantic import Field, StringConstraints, model_validator

from iceshelf_capture.models import Record
from iceshelf_capture.models_observation import Engine

MAX_DIRECTORIES = 32
MAX_OCR_LANGUAGES = 16

# A new value is a compatible addition; renaming or removing one, or changing its meaning,
# needs readiness/2.
CheckName = Literal["isolation", "pdfium", "qpdf", "zxing", "tesseract", "tessdata", "storage"]
READINESS_CHECKS: Mapping[CheckName, str] = MappingProxyType(
    {
        "isolation": "One synthetic job ran through the normal worker launcher in strict "
        "isolation, and the worker observed its own confinement.",
        "pdfium": "pypdfium2 is in the declared range, PDFium is a supported build, and it "
        "rendered the job's page.",
        "qpdf": "pikepdf is in the declared range and opened the job's input through QPDF.",
        "zxing": "zxing-cpp is in the declared range and scanned an image in the worker.",
        "tesseract": "Tesseract 5 initialized with every requested OCR language.",
        "tessdata": "The language data of one requested OCR language is present.",
        "storage": "One named directory took a synced temporary file and has the requested "
        "free space.",
    }
)
FIXED_CHECKS: tuple[CheckName, ...] = ("isolation", "pdfium", "qpdf", "zxing", "tesseract")
ENGINE_CHECKS: tuple[CheckName, ...] = ("pdfium", "qpdf", "zxing", "tesseract")
_WORKER: tuple[CheckName, ...] = (*ENGINE_CHECKS, "tessdata")

ReadinessReason = Literal[
    "isolation_unavailable",
    "installation_mismatch",
    "isolation_not_enforced",
    "worker_timeout",
    "worker_crash",
    "worker_resource_limit",
    "worker_protocol",
    "worker_failed",
    "no_worker_result",
    "not_requested",
    "engine_unavailable",
    "engine_failed",
    "version_unsupported",
    "build_unsupported",
    "tessdata_missing",
    "directory_missing",
    "not_a_directory",
    "not_writable",
    "no_space",
    "below_threshold",
    "io_error",
    "storage_timeout",
    "probe_limit",
]


class ReasonRule(NamedTuple):
    status: Literal["failed", "skipped"]
    checks: tuple[CheckName, ...]
    meaning: str


READINESS_REASONS: Mapping[ReadinessReason, ReasonRule] = MappingProxyType(
    {
        "isolation_unavailable": ReasonRule(
            "failed",
            ("isolation",),
            "Strict isolation cannot be established: bubblewrap, user namespaces, or "
            "libseccomp are missing or denied.",
        ),
        "installation_mismatch": ReasonRule(
            "failed",
            ("isolation",),
            "The strict worker resolves other Python packages than the caller.",
        ),
        "isolation_not_enforced": ReasonRule(
            "failed",
            ("isolation",),
            "The worker ran without its seccomp filter, no-new-privileges flag, dropped "
            "capabilities, user namespace, or loopback-only network.",
        ),
        "worker_timeout": ReasonRule(
            "failed", ("isolation",), "The worker did not answer within the timeout."
        ),
        "worker_crash": ReasonRule(
            "failed",
            ("isolation",),
            "The worker ended abnormally or failed without a classified result.",
        ),
        "worker_resource_limit": ReasonRule(
            "failed", ("isolation",), "The worker exceeded a CPU, memory, or file-size limit."
        ),
        "worker_protocol": ReasonRule(
            "failed", ("isolation",), "The request to or the response from the worker was invalid."
        ),
        "worker_failed": ReasonRule(
            "failed",
            ("isolation",),
            "The job failed for another reason, for example while staging its input.",
        ),
        "no_worker_result": ReasonRule(
            "skipped", _WORKER, "Not checked, because the worker returned no result."
        ),
        "not_requested": ReasonRule("skipped", ("tesseract",), "No OCR language was requested."),
        "engine_unavailable": ReasonRule(
            "failed", ENGINE_CHECKS, "The engine could not be loaded in the worker."
        ),
        "engine_failed": ReasonRule(
            "failed",
            ENGINE_CHECKS,
            "The engine loaded but failed the job: open, render, scan, or initialization.",
        ),
        "version_unsupported": ReasonRule(
            "failed",
            ("pdfium", "qpdf", "zxing"),
            "The installed binding is outside the range this package declares, or its "
            "version cannot be read.",
        ),
        "build_unsupported": ReasonRule(
            "failed",
            ("pdfium",),
            "The PDFium binary has an origin or feature flags outside the supported window.",
        ),
        "tessdata_missing": ReasonRule(
            "failed",
            ("tesseract", "tessdata"),
            "Language data of a requested OCR language is missing.",
        ),
        "directory_missing": ReasonRule("failed", ("storage",), "The directory does not exist."),
        "not_a_directory": ReasonRule(
            "failed", ("storage",), "The path or one of its parents is not a directory."
        ),
        "not_writable": ReasonRule(
            "failed", ("storage",), "A temporary file cannot be created or synced in it."
        ),
        "no_space": ReasonRule(
            "failed",
            ("storage",),
            "Writing or syncing the temporary file failed for lack of space or quota.",
        ),
        "below_threshold": ReasonRule(
            "failed",
            ("storage",),
            "The space available to unprivileged users is below the requested threshold.",
        ),
        "io_error": ReasonRule(
            "failed",
            ("storage",),
            "Another operating-system error, including a temporary file it could not remove.",
        ),
        "storage_timeout": ReasonRule(
            "failed",
            ("storage",),
            "The write test, or one still running for the directory from an earlier call, did "
            "not finish within the timeout.",
        ),
        "probe_limit": ReasonRule(
            "failed",
            ("isolation", "storage"),
            "Not run, because earlier readiness probes that are still running reached their limit.",
        ),
    }
)
_TARGETED: tuple[CheckName, ...] = ("tessdata", "storage")


def reason_status(reason: ReadinessReason | None) -> Literal["ok", "failed", "skipped"]:
    return "ok" if reason is None else READINESS_REASONS[reason].status


class ReadinessCheck(Record):
    check: CheckName
    # 1-based number of the OCR language or directory in the request; never its value.
    target: Annotated[int, Field(ge=1)] | None = None
    status: Literal["ok", "failed", "skipped"]
    reason: ReadinessReason | None = None

    @model_validator(mode="after")
    def _consistent(self) -> "ReadinessCheck":
        if (self.target is None) == (self.check in _TARGETED):
            raise ValueError("Exactly the tessdata and storage checks name a target.")
        rule = READINESS_REASONS.get(self.reason) if self.reason is not None else None
        if self.status == "ok" and self.reason is not None:
            raise ValueError("A passed check has no reason.")
        if self.status != "ok" and (
            rule is None or rule.status != self.status or self.check not in rule.checks
        ):
            raise ValueError("A failed or skipped check needs a reason of its vocabulary.")
        return self


Version = Annotated[str, StringConstraints(pattern=r"^[0-9A-Za-z][0-9A-Za-z.+!-]{0,63}$")]


class Readiness(Record):
    schema_version: Literal["readiness/1"] = "readiness/1"
    status: Literal["ready", "not_ready"]
    package_version: Version
    checks: tuple[ReadinessCheck, ...] = Field(
        max_length=len(FIXED_CHECKS) + MAX_OCR_LANGUAGES + MAX_DIRECTORIES
    )
    # Identities of the engines the worker read: name, version, and build parameters.
    engines: tuple[Engine, ...] = Field(default=(), max_length=8)

    @model_validator(mode="after")
    def _ordered(self) -> "Readiness":
        names = [check.check for check in self.checks]
        languages = [check.target for check in self.checks if check.check == "tessdata"]
        directories = [check.target for check in self.checks if check.check == "storage"]
        expected = [*FIXED_CHECKS, *["tessdata"] * len(languages), *["storage"] * len(directories)]
        if (
            names != expected
            or languages != list(range(1, len(languages) + 1))
            or directories != list(range(1, len(directories) + 1))
            or (self.checks[4].reason == "not_requested") != (not languages)
        ):
            raise ValueError("Checks must follow the fixed order with consecutive targets.")
        if (self.status == "ready") == any(check.status == "failed" for check in self.checks):
            raise ValueError("A report is ready exactly when no check failed.")
        return self


# Internal worker/1 shape of the readiness job: observations, not decisions.


class IsolationFacts(Record):
    """What the worker read about its own process after its seccomp filter was installed."""

    seccomp_filter: bool
    no_new_privileges: bool
    capabilities_dropped: bool
    user_namespace: bool
    network_isolated: bool

    @property
    def enforced(self) -> bool:
        return all(self.model_dump().values())


EngineReason = Literal[
    "engine_unavailable",
    "engine_failed",
    "version_unsupported",
    "build_unsupported",
    "tessdata_missing",
    "not_requested",
]


class EngineCheck(Record):
    check: Literal["pdfium", "qpdf", "zxing", "tesseract"]
    reason: EngineReason | None = None

    @model_validator(mode="after")
    def _applies(self) -> "EngineCheck":
        if self.reason is not None and self.check not in READINESS_REASONS[self.reason].checks:
            raise ValueError("The reason does not apply to this engine.")
        return self


class ReadinessProbe(Record):
    isolation: IsolationFacts
    engines: tuple[EngineCheck, ...] = Field(min_length=4, max_length=4)
    # Presence of each requested language's data, in request order.
    tessdata: tuple[bool, ...] = Field(default=(), max_length=MAX_OCR_LANGUAGES)
    identities: tuple[Engine, ...] = Field(default=(), max_length=8)

    @model_validator(mode="after")
    def _ordered(self) -> "ReadinessProbe":
        if tuple(engine.check for engine in self.engines) != ENGINE_CHECKS:
            raise ValueError("The probe names the engine checks in their fixed order.")
        if (self.engines[3].reason == "not_requested") != (not self.tessdata):
            raise ValueError("Tesseract is not requested exactly when no language is.")
        return self
