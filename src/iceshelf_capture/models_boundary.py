"""Model-independent boundary evidence and explicit owner policy; no page text."""

from typing import Annotated, Literal

from pydantic import Field, TypeAdapter, ValidationError, model_validator

from iceshelf_capture.errors import CaptureError
from iceshelf_capture.geometry import Point
from iceshelf_capture.models import Record
from iceshelf_capture.models_observation import Name, Sha256


class Producer(Record):
    engine: Name
    engine_version: Name
    provider: Name
    prompt_revision: Name


class Cue(Record):
    kind: Literal[
        "letterhead",
        "page_number",
        "sender",
        "recipient",
        "date",
        "subject",
        "salutation",
        "closing",
        "layout_change",
        "blank_page",
        "other",
    ]
    page: Literal["this", "previous"]
    location: tuple[Point, ...] | None = None


class Boundary(Record):
    source_page_id: str
    decision: Literal["starts_document", "continues", "undecided"]
    confidence: float | None = Field(ge=0, le=1, allow_inf_nan=False)
    cues: tuple[Cue, ...] = Field(default=(), max_length=16)

    @model_validator(mode="after")
    def _evidence(self) -> "Boundary":
        if self.decision == "undecided":
            if self.confidence is not None:
                raise ValueError("Undecided boundaries require null confidence.")
        elif self.confidence is None or not self.cues:
            raise ValueError("Decided boundaries require confidence and cues.")
        return self


class BoundarySet(Record):
    schema_version: Literal["boundary-set/1"] = "boundary-set/1"
    source_sha256: Sha256
    producer: Producer
    boundaries: tuple[Boundary, ...]


class BoundaryV2(Boundary):
    comparison_page_id: str | None
    undecided_reason: (
        Literal[
            "no_comparison",
            "blank_skipped",
            "request_failed",
            "invalid_answer",
            "model_unsure",
            "insert_conflict",
            "comparison_mismatch",
            "members_disagree",
        ]
        | None
    )

    @model_validator(mode="after")
    def _comparison(self) -> "BoundaryV2":
        if (self.decision == "undecided") != (self.undecided_reason is not None):
            raise ValueError("Undecided reason must match the decision.")
        if self.decision == "undecided" and self.cues:
            raise ValueError("Undecided boundaries cannot have cues.")
        if self.comparison_page_id == self.source_page_id:
            raise ValueError("Comparison page must differ from the source page.")
        if self.comparison_page_id is None and (
            self.decision != "undecided" or any(c.page == "previous" for c in self.cues)
        ):
            raise ValueError("Comparison page is required.")
        if self.decision == "undecided" and (self.comparison_page_id is None) != (
            self.undecided_reason in ("no_comparison", "blank_skipped")
        ):
            raise ValueError("Undecided reason must match the comparison page.")
        return self


class BoundarySetV2(Record):
    schema_version: Literal["boundary-set/2"] = "boundary-set/2"
    source_sha256: Sha256
    producer: Producer
    boundaries: tuple[BoundaryV2, ...]


_boundary_adapter = TypeAdapter(
    Annotated[BoundarySet | BoundarySetV2, Field(discriminator="schema_version")]
)


def load_boundary_set(data: str | bytes) -> BoundarySet | BoundarySetV2:
    """Read either boundary set schema without echoing rejected input."""
    try:
        return _boundary_adapter.validate_json(data)
    except ValidationError:
        raise CaptureError("Invalid boundary set schema.", code="SCHEMA_INVALID") from None


class BoundaryPolicy(Record):
    schema_version: Literal["boundary-policy/1"] = "boundary-policy/1"
    min_confidence: float = Field(gt=0, le=1, allow_inf_nan=False)
    approved: tuple[Producer, ...] = Field(min_length=1, max_length=8)
    release: Literal["review", "automatic"]
    separators: Literal["authoritative", "review_conflicts"]


class BoundaryEvidence(Record):
    """A verbatim page record together with its producer, embedded in a proposal."""

    record: BoundaryV2 | Boundary
    producer: Producer
