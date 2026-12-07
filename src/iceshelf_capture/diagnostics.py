"""``error/1``: the stable, safe description of a failed operation (#187).

``error_report`` classifies every exception a supported operation can raise, so a host maps
one code set into its own job, HTTP, or UI contract. It needs no host types and never reads
an exception's text for anything but a project-authored message: validation errors show
locations and error types, operating-system errors their errno name, and an unexpected
exception only its type name (the rules of ``cli_errors``, #91).
"""

import errno
from typing import Literal

from pydantic import Field, JsonValue, ValidationError

from iceshelf_capture.cli_errors import render, validation_issues
from iceshelf_capture.errors import CATALOGUE, Action, CaptureError, ErrorCode
from iceshelf_capture.models import Record

# Above the longest validation summary (eight issues); a project message stays below 300.
MAX_MESSAGE = 2000


class ErrorReport(Record):
    """What failed (``code``), who resolves it (``action``), and safe details.

    ``message`` is for people and is not stable. ``context`` holds numbers and fixed
    vocabulary only. A consumer that meets an unknown code falls back to ``action``.
    """

    schema_version: Literal["error/1"] = "error/1"
    code: ErrorCode
    action: Action
    message: str = Field(min_length=1, max_length=MAX_MESSAGE)
    context: dict[str, JsonValue]


def _classify(error: BaseException) -> tuple[ErrorCode, dict[str, JsonValue]]:
    if isinstance(error, CaptureError):
        # A subclass outside this package may carry a code the catalogue does not know.
        code = error.code if error.code in CATALOGUE else "REJECTED"
        return code, dict(error.context)
    if isinstance(error, ValidationError):
        shown, total = validation_issues(error)
        marked = getattr(error, "capture_code", None)  # set by errors.mark
        code = marked if marked in CATALOGUE else "SCHEMA_INVALID"
        return code, {"issues": list(shown), "total": total}
    if isinstance(error, FileExistsError):
        return "OUTPUT_EXISTS", {"errno": "EEXIST"}
    if isinstance(error, OSError):
        return "IO_ERROR", {"errno": errno.errorcode.get(error.errno or 0, "OSError")}
    return "INTERNAL", {"type": type(error).__name__}


def error_report(error: BaseException) -> ErrorReport:
    """The ``error/1`` report of an exception raised by a supported operation."""
    code, context = _classify(error)
    if isinstance(error, (CaptureError, ValidationError, OSError)):
        message = render(error)
    else:
        # Foreign exception text may quote paths, values, or document content.
        message = f"Internal error ({type(error).__name__})."
    fields = {
        "code": code,
        "action": CATALOGUE[code].action,
        "message": message[:MAX_MESSAGE] or code,
    }
    try:
        return ErrorReport(**fields, context=context)
    except ValidationError:
        # A subclass outside this package supplied a context that is not plain JSON.
        return ErrorReport(**fields, context={})
