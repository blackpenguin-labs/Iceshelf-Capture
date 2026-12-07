"""Public CLI diagnostics: bounded, fixed wording without rejected values or caller paths.

Pydantic's rendered messages embed the rejected input (``input_value=...``) and, for
discriminated unions, the submitted tag. Operating-system errors embed the caller's file
names. Only fixed vocabulary reaches the user: error types, validated field locations,
and an errno symbol.
"""

import errno
from typing import Any, Union

from pydantic import BaseModel, ValidationError

from iceshelf_capture.errors import CaptureError
from iceshelf_capture.safe_validation import MAX_ISSUES, TAG_FIELDS, is_project_model, issues

MAX_MESSAGE = 300


def _project_models() -> list[type[BaseModel]]:
    found, pending = [], [BaseModel]
    while pending:
        for model in pending.pop().__subclasses__():
            pending.append(model)
            if is_project_model(model):
                found.append(model)
    return found


def _root(error: ValidationError) -> Any:
    """The model a failed validation started from: by title, else any schema-tagged model.

    The first location part of a tagged union is a tag, which resolves the model; nothing
    else is trusted, so an unknown root only means more redaction.
    """
    models = _project_models()
    named = [model for model in models if model.__name__ == error.title]
    if len(named) == 1:
        return named[0]
    tagged = [model for model in models if any(name in model.model_fields for name in TAG_FIELDS)]
    return Union[tuple(tagged)] if len(tagged) > 1 else None  # noqa: UP007


def validation_issues(error: ValidationError) -> tuple[list[str], int]:
    """At most ``MAX_ISSUES`` issues as ``location: type`` and the total count."""
    return issues(error, _root(error))


def validation_summary(error: ValidationError) -> str:
    """Locations and error types only; an input-derived location part becomes a token."""
    shown, total = validation_issues(error)
    noun = "error" if total == 1 else "errors"
    more = "; ..." if total > MAX_ISSUES else ""
    return f"Invalid input ({total} validation {noun}): {'; '.join(shown)}{more}"


class InvalidPlan(CaptureError):
    """A plan file that fails its schema: the validation text, reported as ``PLAN_INVALID``.

    ``parse_plan`` reports the same input under that code, so the CLI and the Python API agree.
    """

    code = "PLAN_INVALID"

    def __init__(self, error: ValidationError) -> None:
        shown, total = validation_issues(error)
        self.summary = validation_summary(error)
        super().__init__(self.summary, context={"issues": shown, "total": total})


def os_summary(error: OSError) -> str:
    """The errno symbol only: strerror and filename carry the caller's paths."""
    return f"File system access failed ({errno.errorcode.get(error.errno or 0, 'OSError')})."


def capture_summary(error: Exception) -> str:
    """A project-authored message, collapsed to one bounded line."""
    text = " ".join(str(error).split())
    return text if len(text) <= MAX_MESSAGE else text[: MAX_MESSAGE - 3] + "..."


def render(error: Exception) -> str:
    if isinstance(error, InvalidPlan):
        return error.summary
    if isinstance(error, ValidationError):
        return validation_summary(error)
    if isinstance(error, OSError):
        return os_summary(error)
    return capture_summary(error)
