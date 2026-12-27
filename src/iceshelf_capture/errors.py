"""Error types shared by the parent process and the isolated worker (no native imports).

Every error of a supported operation has a stable ``code`` from the ``error/1`` catalogue
below (#187). Messages are for people and may change; a consumer decides by ``code`` and by
the catalogue's ``action``. ``iceshelf_capture.diagnostics.error_report`` also classifies
the exceptions that are not a ``CaptureError`` (validation and operating-system errors).
"""

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from types import MappingProxyType
from typing import Any, Literal, NamedTuple

IsolationCode = Literal[
    "ISOLATION_UNAVAILABLE",
    "INPUT_REJECTED",
    "WORKER_TIMEOUT",
    "RESOURCE_LIMIT",
    "WORKER_CRASH",
    "WORKER_PROTOCOL",
    "OUTPUT_INVALID",
    "OCR_UNAVAILABLE",
]

# Fixed, sanitized messages: no paths, document text, environment, or raw worker stderr.
MESSAGES: dict[IsolationCode, str] = {
    "ISOLATION_UNAVAILABLE": "Strict isolation is unavailable on this host. Check bubblewrap, "
    "user namespaces, libseccomp, and the Python installation.",
    "INPUT_REJECTED": "The PDF was rejected by the isolated parser.",
    "WORKER_TIMEOUT": "PDF processing exceeded its time limit.",
    "RESOURCE_LIMIT": "PDF processing exceeded a resource limit.",
    "WORKER_CRASH": "The isolated PDF worker terminated abnormally.",
    "WORKER_PROTOCOL": "The isolated PDF worker returned an invalid response.",
    "OUTPUT_INVALID": "Output failed structural validation; result is incomplete.",
    "OCR_UNAVAILABLE": "Text recognition is not usable on this host.",
}

# error/1. The isolation codes keep their names and meaning; a new code is a compatible
# addition, a removed or redefined one needs error/2.
ErrorCode = Literal[
    "REJECTED",
    "SCHEMA_INVALID",
    "PLAN_INVALID",
    "PLAN_STALE",
    "UNSUPPORTED_FEATURE",
    "DESKEW_REJECTED",
    "OUTPUT_EXISTS",
    "RUN_COMPLETE",
    "RUN_BUSY",
    "RESUME_MISMATCH",
    "RUN_BLOCKED",
    "IO_ERROR",
    "INTERNAL",
    IsolationCode,
]

# Who resolves the failure. ``correct``: the requester changes the input, plan, or request;
# the unchanged request fails again. ``recover``: the host follows the recovery procedure of
# the run directory (read its status first). ``operator``: the installation or host.
# No action says that Apply or a host publication may simply be repeated.
Action = Literal["correct", "recover", "operator"]

# How a worker that still answered describes its own WORKER_CRASH (``context["worker"]``).
WorkerFailureKind = Literal["internal_error", "os_error"]
WORKER_FAILURES: dict[WorkerFailureKind, str] = {
    "internal_error": "The worker reported an internal error.",
    "os_error": "The worker reported an operating-system error.",
}


# Which output check rejected an OUTPUT_INVALID (``context["check"]``, #207). Fixed vocabulary:
# one value per raise site, never text, paths, or document content. A new value is a
# compatible addition; renaming or removing one needs error/2.
OutputCheck = Literal[
    "output_size",
    "output_unreadable",
    "output_pages",
    "batch_verification",
    "feature_evidence",
    "page_geometry",
    "page_links",
    "document_features",
    "stray_objects",
    "feature_removals",
    "feature_report",
    "annotation_copy",
    "form_actions",
    "form_write",
    "deskew_provenance",
    "deskew_annotations",
    "deskew_wrapper",
    "deskew_preservation",
    "deskew_foreground",
    "deskew_crop",
    "textlayer_source",
    "textlayer_font",
    "textlayer_page_state",
    "textlayer_program",
    "textlayer_structure",
    "textlayer_preservation",
    "textlayer_placement",
    "textlayer_text",
    "object_graph_bound",
    "raster_size",
    "raster_empty",
]
OUTPUT_CHECKS: Mapping[OutputCheck, str] = MappingProxyType(
    {
        "output_size": "An output file is empty or larger than the file-size limit.",
        "output_unreadable": "The fresh verification worker could not read an output as a PDF.",
        "output_pages": "An output's pages, rotations, or page digests differ from the plan.",
        "batch_verification": "The verification worker did not return one result per output.",
        "feature_evidence": "The verification evidence of an output is incomplete.",
        "page_geometry": "An output page's boxes differ from its source page.",
        "page_links": "An output page's links differ from the expected links.",
        "document_features": "An output's document features, form, layers, or outline differ.",
        "stray_objects": (
            "An output keeps a stale form object, an annotation copy, or the catalog of a source."
        ),
        "feature_removals": "The transform's removals differ from the planned feature report.",
        "feature_report": "A run's features.json differs from the report of this Apply.",
        "annotation_copy": "Copying a page's annotations or link targets lost an entry.",
        "form_actions": "Removing form actions exceeded the action depth bound.",
        "form_write": "The written form fields or widgets differ from the planned form.",
        "deskew_provenance": "Deskew records differ from the deskewed output pages.",
        "deskew_annotations": "A deskewed page's source page has annotations.",
        "deskew_wrapper": "A deskewed page is not its source content inside the deskew wrapper.",
        "deskew_preservation": "A deskewed page's boxes, rotation, or resources differ.",
        "deskew_foreground": "A deskewed page's foreground does not map onto its source page.",
        "deskew_crop": "A deskewed page's foreground lies outside its visible area.",
        "textlayer_source": "The text-layer source differs from its text-layer plan.",
        "textlayer_font": "The text-layer font differs from the planned font.",
        "textlayer_page_state": "A page program is unbalanced or exceeds the instruction bound.",
        "textlayer_program": "A generated text-layer program differs from the planned one.",
        "textlayer_structure": "A text-layer page differs from its source page plus the layer.",
        "textlayer_preservation": "The text layer changed the catalog, a page, or a resource.",
        "textlayer_placement": "Extracted text does not lie on its planned position.",
        "textlayer_text": "Extracted text misses a planned line.",
        "object_graph_bound": "A compared PDF object graph exceeds the traversal bound.",
        "raster_size": "A rendered page raster differs from its computed page geometry.",
        "raster_empty": "A rendered page raster has no pixels.",
    }
)


class CatalogueEntry(NamedTuple):
    action: Action
    meaning: str


CATALOGUE: Mapping[ErrorCode, CatalogueEntry] = MappingProxyType(
    {
        "REJECTED": CatalogueEntry(
            "correct",
            "The request, an argument, or supplied evidence was rejected and no more "
            "specific code applies.",
        ),
        "SCHEMA_INVALID": CatalogueEntry(
            "correct",
            "A JSON document other than a plan (layout, profile, policy, evidence) does not "
            "match its schema or size bound.",
        ),
        "PLAN_INVALID": CatalogueEntry(
            "correct",
            "The plan is malformed, exceeds a bound, has a wrong digest, or violates page "
            "accounting. Create a new plan; never patch a digest.",
        ),
        "PLAN_STALE": CatalogueEntry(
            "correct",
            "The given sources are not the ones the plan was made for (number or content). "
            "Inspect again and create a new plan.",
        ),
        "UNSUPPORTED_FEATURE": CatalogueEntry(
            "correct",
            "The PDF uses a feature that this operation cannot keep, merge, or transform.",
        ),
        "DESKEW_REJECTED": CatalogueEntry(
            "correct",
            "The deskew of one or more pages was rejected. Drop it for exactly those pages "
            "and plan again.",
        ),
        "INPUT_REJECTED": CatalogueEntry(
            "correct",
            "The source is not an acceptable PDF: not a regular file, outside the size "
            "bounds, unreadable, encrypted, or rejected by the isolated parser.",
        ),
        "WORKER_TIMEOUT": CatalogueEntry(
            "correct",
            "The bounded work exceeded its time limit. The same request repeats the same "
            "bounded work.",
        ),
        "RESOURCE_LIMIT": CatalogueEntry(
            "correct",
            "The bounded work exceeded a memory, CPU, file-size, or pixel limit. The same "
            "request fails again.",
        ),
        "OUTPUT_EXISTS": CatalogueEntry(
            "recover",
            "The destination exists and nothing was overwritten. For a run directory read "
            "its status; for any other file choose a new destination.",
        ),
        "RUN_COMPLETE": CatalogueEntry(
            "recover",
            "The run is complete, verified by the status check, and immutable. Continue from "
            "its receipt; do not apply again.",
        ),
        "RUN_BUSY": CatalogueEntry(
            "recover",
            "Another process holds the run directory. Wait for it and read the run status.",
        ),
        "RESUME_MISMATCH": CatalogueEntry(
            "recover",
            "Resume was asked with another plan, source set, limits, isolation mode, or "
            "package and engine versions than the run started with. Resume with the "
            "original request and installation, or start a new run in a new directory.",
        ),
        "RUN_BLOCKED": CatalogueEntry(
            "operator",
            "The run directory is missing its journal, inconsistent, changed from outside, "
            "or records a completion without valid evidence. Nothing was changed; do not "
            "publish from it.",
        ),
        "IO_ERROR": CatalogueEntry(
            "operator",
            "The operating system refused a file operation (context: errno name).",
        ),
        "ISOLATION_UNAVAILABLE": CatalogueEntry(
            "operator",
            "Strict isolation cannot be established on this host. Context `worker` is "
            "`unsupported_installation` if the caller and worker cannot resolve the same "
            "required Python packages.",
        ),
        "OCR_UNAVAILABLE": CatalogueEntry(
            "operator",
            "Text recognition is not usable on this host: the requested language data or the "
            "glyphless font is missing, or the engine does not start. The document was not "
            "judged. A language that the profile should not name ends here as well.",
        ),
        "WORKER_CRASH": CatalogueEntry(
            "operator",
            "The isolated worker failed without a classified result. Context `worker` is "
            "`internal_error` or `os_error` when the worker ran and reported the failure "
            "itself, and absent when the process died or could not be started.",
        ),
        "WORKER_PROTOCOL": CatalogueEntry(
            "operator",
            "The request to or the response from the isolated worker was invalid.",
        ),
        "OUTPUT_INVALID": CatalogueEntry(
            "operator",
            "The produced output failed verification; no result was published. Context "
            "`check` names the output check that failed (see `OUTPUT_CHECKS`).",
        ),
        "INTERNAL": CatalogueEntry(
            "operator",
            "An unexpected error outside the catalogue (context: exception type name).",
        ),
    }
)

_NO_CONTEXT: Mapping[str, Any] = MappingProxyType({})


def mark(error: BaseException, code: ErrorCode) -> None:
    """Give a foreign exception a catalogue code without changing its type.

    A plan model that fails revalidation raises pydantic's ``ValidationError``, which
    existing callers catch; ``diagnostics.error_report`` reads the mark and reports the
    same ``PLAN_INVALID`` as for a plan file.
    """
    error.capture_code = code  # type: ignore[attr-defined]


class CaptureError(ValueError):
    """A rejected input, plan or output destination.

    ``code`` is an ``ErrorCode``. ``context`` holds JSON values that are safe to log: numbers
    and fixed vocabulary, never paths, document text, or caller-supplied text.
    """

    code: ErrorCode = "REJECTED"
    context: Mapping[str, Any] = _NO_CONTEXT

    def __init__(
        self,
        *args: object,
        code: ErrorCode | None = None,
        context: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(*args)
        # Instance attributes travel in ``__dict__`` and so survive pickling.
        if code is not None:
            self.code = code
        if context:
            self.context = dict(context)


class IsolationError(CaptureError):
    """A failure at the process boundary, reported with a stable code and fixed message."""

    def __init__(
        self,
        code: IsolationCode,
        detail: str | None = None,
        *,
        context: Mapping[str, Any] | None = None,
    ) -> None:
        # detail is a short, already-sanitized reason (e.g. an input-validation message);
        # never pass raw stderr, paths, or exception text from the worker.
        if (
            context
            and "check" in context
            and (code != "OUTPUT_INVALID" or context["check"] not in OUTPUT_CHECKS)
        ):
            # A programming error, not a capture failure: deliberately not a ValueError, which
            # every CaptureError is and which callers catch as a rejection.
            raise TypeError("Only OUTPUT_INVALID names a check, from OUTPUT_CHECKS.")
        self.detail = detail
        message = MESSAGES[code] if detail is None else f"{MESSAGES[code]} {detail}"
        super().__init__(f"{code}: {message}", code=code, context=context)

    def __reduce__(self):
        # The message is derived, so rebuild from code and detail (a caller's task pool).
        state = {"context": dict(self.context)} if self.context else None
        return type(self), (self.code, self.detail), state


def output_invalid(check: OutputCheck) -> IsolationError:
    """The ``OUTPUT_INVALID`` of one named output check; every raise site goes through here."""
    return IsolationError("OUTPUT_INVALID", context={"check": check})


DeskewRejectionReason = Literal[
    "page_class", "unbalanced", "uncertain_paper", "truncation", "annotations"
]


@dataclass(frozen=True)
class RejectedDeskew:
    """One layout/2 page whose deskew compose rejected, addressed without paths or content.

    ``reference`` is the human page reference as written in the layout (for example
    ``1:1@180~0.41``); ``output_index`` and ``page_index`` are 1-based positions in the
    layout. ``truncation`` means the page needs a scale below the configured ``min_fit_scale``.
    """

    reference: str
    output_index: int
    page_index: int
    reason: DeskewRejectionReason


class DeskewRejectedError(CaptureError):
    """Compose rejected the deskew of one or more pages; ``rejected`` lists all of them.

    The message names the first rejected page and the count of further ones. A caller can
    drop the deskew of exactly the listed pages and plan again.
    """

    code = "DESKEW_REJECTED"

    def __init__(self, message: str, rejected: tuple[RejectedDeskew, ...]) -> None:
        super().__init__(message)
        self.rejected = rejected

    @property
    def context(self) -> Mapping[str, Any]:  # type: ignore[override]
        # ``reference`` is validated layout grammar (digits and fixed symbols), not free text.
        return {"rejected": [asdict(item) for item in self.rejected]}

    def __reduce__(self):
        # Keep ``rejected`` across process boundaries (pickle), e.g. a caller's task pool.
        return type(self), (str(self), self.rejected)
