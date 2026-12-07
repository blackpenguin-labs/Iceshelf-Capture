"""Deterministic boundary validation and the separator-priority decision table."""

from iceshelf_capture.errors import CaptureError
from iceshelf_capture.models import Record
from iceshelf_capture.models_boundary import (
    BoundaryEvidence,
    BoundaryPolicy,
    BoundarySet,
    BoundarySetV2,
)
from iceshelf_capture.models_proposal import (
    ProposalActionV2,
    ProposalNoticeV2,
    ProposalReviewV2,
)
from iceshelf_capture.publication import canonical_json, sha256


def digest(model: Record) -> str:
    """SHA-256 of a Capture model serialized as canonical JSON."""
    return sha256(canonical_json(model.model_dump(mode="json")))


def validate_set(
    boundaries: BoundarySet | BoundarySetV2, policy: BoundaryPolicy, source_sha, pages
):
    """Validate binding, order and V2 comparison locations against inventory geometry."""
    if boundaries.source_sha256 != source_sha or boundaries.producer not in policy.approved:
        raise CaptureError("Boundary source or producer mismatch.")
    positions = {page.page_id: n for n, page in enumerate(pages)}
    previous = -1
    records = {}
    for record in boundaries.boundaries:
        position = positions.get(record.source_page_id)
        if position is None or position <= previous:
            raise CaptureError("Invalid boundary page references or order.")
        if isinstance(boundaries, BoundarySetV2):
            comparison = record.comparison_page_id
            comparison_position = positions.get(comparison) if comparison is not None else None
            if comparison is not None and (
                comparison_position is None or comparison_position >= position
            ):
                raise CaptureError("Invalid boundary comparison or cue location.")
            for cue in record.cues:
                if cue.location is None:
                    continue
                target = position if cue.page == "this" else comparison_position
                if target is None:
                    raise CaptureError("Invalid boundary comparison or cue location.")
                x0, y0, x1, y1 = pages[target].media_box
                if any(not (0 <= x <= x1 - x0 and 0 <= y <= y1 - y0) for x, y in cue.location):
                    raise CaptureError("Invalid boundary comparison or cue location.")
        records[record.source_page_id] = record
        previous = position
    return records


def decide(
    policy,
    boundary_set,
    record,
    *,
    pid,
    input_start,
    segment_start,
    with_separators,
    review,
    notices,
    actions,
) -> bool:
    """Return whether to split an interior retained page; starts already split today."""
    if record is None:
        return False  # coverage findings were emitted before the separator pass
    evidence = BoundaryEvidence(record=record, producer=boundary_set.producer)
    confident = record.decision != "undecided" and record.confidence >= policy.min_confidence

    def finding(reason, *, notice=False):
        cls = ProposalNoticeV2 if notice else ProposalReviewV2
        (notices if notice else review).append(
            cls(reason=reason, source_page_id=pid, boundary=evidence)
        )

    if input_start:
        return False
    if segment_start:
        if confident and record.decision == "continues" and policy.separators == "review_conflicts":
            finding("boundary_conflicts_with_separator")
        return False
    if with_separators:
        if confident and record.decision == "starts_document":
            if policy.separators == "authoritative":
                finding("boundary_disagrees_with_separator", notice=True)
            else:
                finding("boundary_conflicts_with_separator")
        return False
    if not confident:
        finding("uncertain_boundary")
        return False
    if record.decision == "continues":
        return False
    actions.append(
        ProposalActionV2(
            operation="split",
            source_page_id=pid,
            boundary=evidence,
            reason=(
                f"AI boundary; confidence {record.confidence}; policy sha256:{digest(policy)[:12]}"
            ),
        )
    )
    if policy.release == "review":
        finding("ai_split_requires_review")
    return True
