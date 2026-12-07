"""Small, non-executing orientation hook for separator proposals."""

from iceshelf_capture.errors import CaptureError
from iceshelf_capture.models_proposal import ProposalAction, ProposalNotice, ProposalReview


def propose_orientation(obs, page, human, pid, profile, actions, review, notices):
    items = (
        tuple(
            o
            for o in obs.observations
            if o.kind == "orientation" and o.source_page_id == page.page_id
        )
        if obs
        else ()
    )
    rules = profile.geometry
    if not rules or not rules.orientation:
        if items:
            raise CaptureError("Orientation evidence requires an enabled geometry profile.")
        return human
    if len(items) != 1:
        review.append(ProposalReview(reason="uncertain_orientation", source_page_id=pid))
        return human
    item = items[0]
    if (
        item.review
        or item.orientation_degrees is None
        or item.orientation_confidence is None
        or item.orientation_confidence < rules.min_orientation_confidence
    ):
        finding = ProposalReview if item.orientation_degrees in (90, 180, 270) else ProposalNotice
        target = review if item.orientation_degrees in (90, 180, 270) else notices
        target.append(finding(reason="uncertain_orientation", source_page_id=pid))
        return human
    degrees = item.orientation_degrees
    if degrees:
        actions.append(
            ProposalAction(
                operation="rotate",
                source_page_id=pid,
                evidence=items,
                reason=(
                    f"Clockwise upright correction {degrees}; "
                    f"profile {profile.name} revision {profile.revision}"
                ),
            )
        )
        return f"{human}@{degrees}"
    return human
