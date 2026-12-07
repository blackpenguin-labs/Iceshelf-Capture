"""Traceable proposals: blocking review and informational notices (proposal/1-2)."""

from typing import Annotated, Literal

from pydantic import Field, TypeAdapter, ValidationError, model_validator

from iceshelf_capture.errors import CaptureError
from iceshelf_capture.models import ExclusionReason, Record
from iceshelf_capture.models_batch import (
    InputId,
    Layout,
    LayoutV2,
    PageInstanceId,
    Sha256,
)
from iceshelf_capture.models_boundary import BoundaryEvidence, BoundaryV2
from iceshelf_capture.models_observation import Observation, ProfileRef

ReviewReason = Literal[
    "unreadable_separator_candidate",
    "conflicting_separators",
    "consecutive_separators",
    "no_document_pages",
    "missing_observations",
    "uncertain_orientation",
    "uncertain_skew",
]
NoticeReason = Literal[
    "multiple_codes", "unreadable_code", "uncertain_orientation", "uncertain_skew"
]


class ProposalInput(Record):
    input_id: InputId
    source_sha256: Sha256
    observation_sha256: Sha256 | None


class ProposalAction(Record):
    operation: Literal["split", "exclude", "rotate"]
    source_page_id: PageInstanceId
    evidence: tuple[Observation, ...] = ()
    reason: ExclusionReason


class ProposalFinding[ReasonT](Record):
    """A located finding; its reason vocabulary distinguishes blocking from informational."""

    reason: ReasonT
    source_page_id: PageInstanceId | None = None


ProposalReview = ProposalFinding[ReviewReason]
ProposalNotice = ProposalFinding[NoticeReason]


class Proposal(Record):
    schema_version: Literal["proposal/1"] = "proposal/1"
    profile: ProfileRef
    profile_sha256: Sha256
    inputs: tuple[ProposalInput, ...] = Field(min_length=1)
    actions: tuple[ProposalAction, ...]
    review: tuple[ProposalReview, ...]
    notices: tuple[ProposalNotice, ...] = ()
    status: Literal["ready", "review_required"]
    # Schema-discriminated, so a layout/2 proposal reloads as layout/2.
    layout: Annotated[Layout | LayoutV2, Field(discriminator="schema_version")] | None

    @model_validator(mode="after")
    def _consistent_status(self) -> "Proposal":
        ready = not self.review
        if (self.status == "ready") != ready or (self.layout is not None) != ready:
            raise ValueError("Only ready proposals have a layout; review blocks layout creation.")
        return self


BoundaryReviewReason = Literal[
    "uncertain_boundary",
    "missing_boundary_observations",
    "boundary_conflicts_with_separator",
    "ai_split_requires_review",
]
BoundaryNoticeReason = Literal["boundary_disagrees_with_separator"]
_BOUNDARY_EVIDENCE_REASONS = {
    "uncertain_boundary",
    "boundary_conflicts_with_separator",
    "ai_split_requires_review",
    "boundary_disagrees_with_separator",
}


class ProposalInputV2(Record):
    input_id: InputId
    source_sha256: Sha256
    observation_sha256: Sha256 | None
    boundary_sha256: Sha256


class ProposalActionV2(Record):
    operation: Literal["split", "exclude", "rotate"]
    source_page_id: PageInstanceId
    evidence: tuple[Observation, ...] = ()
    reason: ExclusionReason
    boundary: BoundaryEvidence | None = None

    @model_validator(mode="after")
    def _boundary_split(self) -> "ProposalActionV2":
        if self.boundary is not None and (
            self.operation != "split"
            or self.evidence
            or self.boundary.record.decision != "starts_document"
        ):
            raise ValueError("Only AI splits may carry boundary evidence.")
        return self


class ProposalFindingV2[ReasonT](Record):
    reason: ReasonT
    source_page_id: PageInstanceId | None = None
    boundary: BoundaryEvidence | None = None

    @model_validator(mode="after")
    def _boundary_reason(self) -> "ProposalFindingV2":
        if (self.reason in _BOUNDARY_EVIDENCE_REASONS) != (self.boundary is not None):
            raise ValueError("Boundary evidence must agree with the finding reason.")
        if (
            self.reason in _BOUNDARY_EVIDENCE_REASONS
            or self.reason == "missing_boundary_observations"
        ) and self.source_page_id is None:
            raise ValueError("Boundary findings must be located.")
        return self


ProposalReviewV2 = ProposalFindingV2[ReviewReason | BoundaryReviewReason]
ProposalNoticeV2 = ProposalFindingV2[NoticeReason | BoundaryNoticeReason]


class ProposalV2(Record):
    schema_version: Literal["proposal/2"] = "proposal/2"
    profile: ProfileRef
    profile_sha256: Sha256
    boundary_policy_sha256: Sha256
    inputs: tuple[ProposalInputV2, ...] = Field(min_length=1)
    actions: tuple[ProposalActionV2, ...]
    review: tuple[ProposalReviewV2, ...]
    notices: tuple[ProposalNoticeV2, ...] = ()
    status: Literal["ready", "review_required"]
    layout: Annotated[Layout | LayoutV2, Field(discriminator="schema_version")] | None

    @model_validator(mode="after")
    def _consistent_status(self) -> "ProposalV2":
        ready = not self.review
        if (self.status == "ready") != ready or (self.layout is not None) != ready:
            raise ValueError("Only ready proposals have a layout; review blocks layout creation.")
        if self.schema_version == "proposal/2" and any(
            item.boundary is not None and isinstance(item.boundary.record, BoundaryV2)
            for item in (*self.actions, *self.review, *self.notices)
        ):
            raise ValueError("Proposal/2 cannot contain boundary-set/2 records.")
        return self


class ProposalV3(ProposalV2):
    schema_version: Literal["proposal/3"] = "proposal/3"


_proposal_adapter = TypeAdapter(
    Annotated[Proposal | ProposalV2 | ProposalV3, Field(discriminator="schema_version")]
)


def load_proposal(data: str | bytes) -> Proposal | ProposalV2 | ProposalV3:
    """Read released proposal contracts without echoing rejected content."""
    try:
        return _proposal_adapter.validate_json(data)
    except ValidationError:
        raise CaptureError("Invalid proposal schema.", code="SCHEMA_INVALID") from None
