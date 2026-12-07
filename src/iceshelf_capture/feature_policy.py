"""Fail-closed rewrite/composition policy for separately observed PDF features."""

from iceshelf_capture.errors import CaptureError, IsolationError
from iceshelf_capture.models_features import DocumentFeatures


def check_features(features: DocumentFeatures | None, *, rewrite_only: bool) -> None:
    """Raise UNSUPPORTED_FEATURE when the observed source fails the requested policy."""
    if features is None:
        raise IsolationError("WORKER_PROTOCOL")
    rejected = []
    for present, label in (
        (features.signatures, "digital signature"),
        (features.portfolio, "portfolio"),
        (
            # features/1 and /2 carry no form evidence, so their AcroForm cannot be composed.
            not rewrite_only
            and features.form_problem is None
            and features.acroform
            and features.schema_version in ("features/1", "features/2"),
            "form fields",
        ),
        (
            not rewrite_only and features.form_problem is not None,
            "form fields (malformed, ambiguous, or beyond supported bounds)",
        ),
        (not rewrite_only and features.xfa, "XFA"),
        (
            not rewrite_only
            and (
                features.optional_content_problem is not None
                or (features.schema_version == "features/1" and features.optional_content)
            ),
            "optional content (malformed, ambiguous, or beyond supported bounds)",
        ),
    ):
        if present:
            rejected.append(label)
    if rejected:
        raise CaptureError(
            "The PDF uses features this processing cannot keep: "
            + ", ".join(rejected)
            + ". See the PDF support matrix (#19).",
            code="UNSUPPORTED_FEATURE",
        )
