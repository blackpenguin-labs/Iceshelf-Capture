"""Parent-only separator and policy-bound AI boundary proposals; never execute a layout."""

from collections.abc import Sequence
from pathlib import Path

from iceshelf_capture import blank_pages, deskew_proposals, limits, proposal_boundaries
from iceshelf_capture.batch_planning import MAX_INPUTS, MAX_OUTPUTS, check_batch_limits
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.limits import IsolationMode
from iceshelf_capture.models_batch import (
    Layout,
    LayoutExclusion,
    LayoutOutput,
    LayoutOutputV2,
    LayoutV2,
)
from iceshelf_capture.models_blank import BlankPolicy, InkSet
from iceshelf_capture.models_boundary import BoundaryPolicy, BoundarySet, BoundarySetV2
from iceshelf_capture.models_observation import ObservationSet, ProfileRef
from iceshelf_capture.models_proposal import (
    Proposal,
    ProposalAction,
    ProposalActionV2,
    ProposalInput,
    ProposalInputV2,
    ProposalNotice,
    ProposalNoticeV2,
    ProposalReview,
    ProposalReviewV2,
    ProposalV2,
    ProposalV3,
)
from iceshelf_capture.models_recognition import RecognitionProfile, profile_digest
from iceshelf_capture.pdf_io import _snapshot
from iceshelf_capture.publication import canonical_json, sha256
from iceshelf_capture.recognition import check_stored_comparison
from iceshelf_capture.worker_runner import inventory_snapshot


def propose(
    inputs: Sequence[Path],
    observation_sets: Sequence[ObservationSet | None],
    profile: RecognitionProfile,
    *,
    boundary_policy: BoundaryPolicy | None = None,
    boundary_sets: Sequence[BoundarySet | BoundarySetV2] = (),
    blank_policy: BlankPolicy | None = None,
    ink_sets: Sequence[InkSet] = (),
    isolation: IsolationMode | None = None,
) -> Proposal | ProposalV2 | ProposalV3:
    """Verify bindings/coverage and suggest an explicit layout, never a plan or PDF.

    A boundary policy requires one approved evidence set per input; V2 sets select proposal/3.
    Without a policy the proposal/1 path and its serialized output remain unchanged.
    Observation hashes cover canonical model JSON (not whitespace in a supplied JSON file).
    Missing coverage or ambiguous separator evidence blocks the layout. Multiple valid codes
    and unreadable non-separator candidates are informational notices, not layout blockers.
    Foreign evidence is rejected outright. A blank policy with one ink set per input excludes
    blank pages without ending the document around them; without it nothing changes.
    """
    if not 1 <= len(inputs) <= MAX_INPUTS or len(observation_sets) > len(inputs):
        raise CaptureError("Invalid proposal input/observation count.")
    if boundary_policy is None and boundary_sets:
        raise CaptureError("Boundary sets require a boundary policy.")
    if boundary_policy is not None and len(boundary_sets) != len(inputs):
        raise CaptureError("Exactly one boundary set is required per input.")
    if blank_policy is None and ink_sets:
        raise CaptureError("Ink evidence requires a blank policy.")
    if blank_policy is not None and len(ink_sets) != len(inputs):
        raise CaptureError("Exactly one ink set is required per input.")
    ref = ProfileRef(name=profile.name, revision=profile.revision)
    digest = profile_digest(profile)
    mode = limits.DEFAULT_MODE if isolation is None else isolation
    records, actions, review, outputs, exclusions, inventories = [], [], [], [], [], []
    notices = []
    deskew_present = False
    total_bytes = 0
    separators = set(profile.codes.separator_values) if profile.codes else set()
    separator_symbologies = (
        set(profile.codes.separator_symbologies or profile.codes.symbologies)
        if profile.codes
        else set()
    )
    for k, path in enumerate(inputs, 1):
        data = _snapshot(path)
        total_bytes += len(data)
        if total_bytes > 256 * limits.MiB:
            raise CaptureError("Proposal inputs exceed 256 MiB in total.")
        source_sha = sha256(data)
        inventory = inventory_snapshot(data, mode=mode)
        inventories.append(inventory)
        check_batch_limits(inventories)
        obs = observation_sets[k - 1] if k <= len(observation_sets) else None
        expected = {p.page_id for p in inventory.pages}
        if obs is not None and (
            obs.source_sha256 != source_sha
            or obs.profile != ref
            or obs.profile_sha256 != digest
            or obs.operation != "recognize"
            or any(
                o.source_sha256 != source_sha
                or o.profile != ref
                or o.source_page_id not in expected
                or (
                    o.kind == "code"
                    and (profile.codes is None or o.symbology not in profile.codes.symbologies)
                )
                for o in obs.observations
            )
        ):
            raise CaptureError("Observation source or profile mismatch.")
        records.append(
            ProposalInput(
                input_id=f"input-{k}",
                source_sha256=source_sha,
                observation_sha256=sha256(canonical_json(obs.model_dump(mode="json")))
                if obs is not None
                else None,
            )
        )
        covered = tuple(p.page_number for p in inventory.pages)
        if obs is None or obs.pages != covered:
            review.append(ProposalReview(reason="missing_observations"))
        ink_records = (
            blank_pages.validate_set(ink_sets[k - 1], source_sha, inventory.pages)
            if blank_policy is not None
            else {}
        )
        boundary_records = {}
        with_separators = False
        if boundary_policy is not None:
            boundary_records = proposal_boundaries.validate_set(
                boundary_sets[k - 1], boundary_policy, source_sha, inventory.pages
            )
            for page in inventory.pages:
                if page.page_id not in boundary_records:
                    review.append(
                        ProposalReviewV2(
                            reason="missing_boundary_observations",
                            source_page_id=f"input-{k}:page:{page.page_number}",
                        )
                    )
            with_separators = bool(
                obs
                and any(
                    o.kind == "code"
                    and o.value in separators
                    and o.symbology in separator_symbologies
                    and not o.review
                    for o in obs.observations
                )
            )
        current = []
        previous_separator = False
        pending_evidence = ()
        input_start = True
        for page in inventory.pages:
            pid = f"input-{k}:page:{page.page_number}"
            page_observations = (
                tuple(o for o in obs.observations if o.source_page_id == page.page_id)
                if obs
                else ()
            )
            # Exclusions keep the bare K:P reference; only retained occurrences carry
            # the deskew suffix, and only they make the layout a layout/2.
            human = f"{k}:{page.page_number}"
            if obs is not None:  # Also for a page that the proposal then excludes.
                check_stored_comparison(obs, page.page_number, profile)
            if blank_policy is not None and blank_pages.is_blank(
                blank_policy, ink_records[page.page_id], page_observations
            ):
                # Not a separator: the document around the sheet goes on, and neither the
                # model's decision about this page nor its position counts for anything.
                reason = blank_pages.exclusion_reason(
                    blank_policy, ink_sets[k - 1], ink_records[page.page_id]
                )
                exclusions.append(LayoutExclusion(page=human, reason=reason))
                actions.append(
                    ProposalAction(operation="exclude", source_page_id=pid, reason=reason)
                )
                continue
            codes = tuple(o for o in page_observations if o.kind == "code")
            valid = tuple(o for o in codes if o.value is not None and not o.review)
            invalid = tuple(o for o in codes if o.value is None or o.review)
            values = {o.value for o in valid}
            separator_values = {
                o.value
                for o in valid
                if o.value in separators and o.symbology in separator_symbologies
            }
            separator = bool(separator_values)
            if any(separator or o.symbology in separator_symbologies for o in invalid):
                review.append(
                    ProposalReview(reason="unreadable_separator_candidate", source_page_id=pid)
                )
            if any(not separator and o.symbology not in separator_symbologies for o in invalid):
                notices.append(ProposalNotice(reason="unreadable_code", source_page_id=pid))
            if len(separator_values) > 1:
                review.append(ProposalReview(reason="conflicting_separators", source_page_id=pid))
            if len(values) > 1:
                notices.append(ProposalNotice(reason="multiple_codes", source_page_id=pid))
            if separator:
                if previous_separator:
                    review.append(
                        ProposalReview(reason="consecutive_separators", source_page_id=pid)
                    )
                payload = sorted(separator_values)[0]
                reason = (
                    f"Separator {payload}; profile {profile.name} revision {profile.revision}; "
                    f"sha256:{digest}"
                )
                if len(reason) > 500:
                    raise CaptureError("Separator exclusion reason exceeds 500 characters.")
                exclusions.append(LayoutExclusion(page=human, reason=reason))
                actions.append(
                    ProposalAction(
                        operation="exclude", source_page_id=pid, evidence=codes, reason=reason
                    )
                )
                if current:
                    outputs.append(LayoutOutputV2(pages=tuple(current)))
                    current = []
                pending_evidence = codes
            else:
                if boundary_policy is not None and proposal_boundaries.decide(
                    boundary_policy,
                    boundary_sets[k - 1],
                    boundary_records.get(page.page_id),
                    pid=pid,
                    input_start=input_start,
                    segment_start=previous_separator,
                    with_separators=with_separators,
                    review=review,
                    notices=notices,
                    actions=actions,
                ):
                    outputs.append(LayoutOutputV2(pages=tuple(current)))
                    current = []
                    # The AI action already names this start; do not add a separator action.
                    pending_evidence = ()
                    ai_start = True
                else:
                    ai_start = False
                if not current and not ai_start:
                    actions.append(
                        ProposalAction(
                            operation="split",
                            source_page_id=pid,
                            evidence=pending_evidence,
                            reason=(
                                ("Input boundary" if input_start else "After separator")
                                + f"; profile {profile.name} revision {profile.revision}"
                            ),
                        )
                    )
                    pending_evidence = ()
                from iceshelf_capture.proposal_orientation import propose_orientation

                # #12b hook, retained pages only: confident skew on raster pages becomes
                # a ~DEG suffix after the @DEG orientation; uncertain skew blocks with a
                # located review item, angle-less skew alone is a notice.
                maximum = (
                    profile.geometry.max_skew_degrees
                    if profile.geometry
                    else deskew_proposals.MAX_DESKEW_DEGREES
                )
                suffix = deskew_proposals.page_suffix(page_observations, maximum=maximum)
                if deskew_proposals.page_skew_uncertain(page_observations, maximum=maximum):
                    review.append(ProposalReview(reason="uncertain_skew", source_page_id=pid))
                elif deskew_proposals.page_skew_notice(page_observations):
                    notices.append(ProposalNotice(reason="uncertain_skew", source_page_id=pid))
                oriented = propose_orientation(
                    obs, page, human, pid, profile, actions, review, notices
                )
                current.append(oriented + suffix)
                deskew_present = deskew_present or bool(suffix)
            previous_separator = separator
            input_start = False
        if current:
            outputs.append(LayoutOutputV2(pages=tuple(current)))
    if not outputs:
        review.append(ProposalReview(reason="no_document_pages"))
    if len(outputs) > MAX_OUTPUTS:
        raise CaptureError("Proposal exceeds 100 output documents.")
    if review:
        layout = None
    elif deskew_present:
        layout = LayoutV2(
            schema_version="layout/2",
            outputs=tuple(LayoutOutputV2(pages=output.pages) for output in outputs),
            exclusions=tuple(exclusions),
        )
    else:
        layout = Layout(
            schema_version="layout/1",
            outputs=tuple(LayoutOutput(pages=output.pages) for output in outputs),
            exclusions=tuple(exclusions),
        )
    if boundary_policy is not None:

        def converted(cls, item):
            return (
                item if isinstance(item, cls) else cls.model_validate_json(item.model_dump_json())
            )

        proposal_type = (
            ProposalV3 if any(isinstance(s, BoundarySetV2) for s in boundary_sets) else ProposalV2
        )
        return proposal_type(
            profile=ref,
            profile_sha256=digest,
            boundary_policy_sha256=proposal_boundaries.digest(boundary_policy),
            inputs=tuple(
                ProposalInputV2(
                    **record.model_dump(),
                    boundary_sha256=proposal_boundaries.digest(boundary_set),
                )
                for record, boundary_set in zip(records, boundary_sets, strict=True)
            ),
            actions=tuple(converted(ProposalActionV2, item) for item in actions),
            review=tuple(converted(ProposalReviewV2, item) for item in review),
            notices=tuple(converted(ProposalNoticeV2, item) for item in notices),
            status="review_required" if review else "ready",
            layout=layout,
        )
    return Proposal(
        profile=ref,
        profile_sha256=digest,
        inputs=tuple(records),
        actions=tuple(actions),
        review=tuple(review),
        notices=tuple(notices),
        status="review_required" if review else "ready",
        layout=layout,
    )
