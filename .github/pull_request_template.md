## Problem and result

<!-- Concrete trigger, previous and new behavior; for documentation-only changes, the corrected statement. -->

## Issue reference and scope

<!-- Closes #N only with full acceptance; otherwise Refs #N. Name the roadmap stage and scope boundaries. -->

- Issue(s):
- Roadmap stage:
- Included / deliberately still open:

## Contracts and integrity

<!-- Complete only what is affected; otherwise "not affected" with a short reason. -->

- Schema/CLI/API compatibility and migration, if any:
- Originals, source/occurrence mapping, geometry, and text provenance:
- Plan digest, resume, and completion/publication boundary:
- Tenant permissions, data release, external calls, licenses, or new dependencies:

## Validation actually executed

<!-- No green checkmarks for checks that did not run. Every row is exactly one of PASS, FAIL,
or NOT_RUN; a skipped check is NOT_RUN with its reason. A test that was written or documented
and a test that was executed are separate rows. Test domain changes specifically;
documentation/template changes need a suitable content, link, or syntax check, not an
artificial package/load test. -->

- Base commit (`git merge-base` with the target branch):
- Head commit the results below were produced on:

| Check / command | Result (PASS / FAIL / NOT_RUN) | Evidence (output, run and job ID) or reason for NOT_RUN |
| --- | --- | --- |
| | | |

<!-- For PDF changes: suitable synthetic success/failure case; check original hash and
content/order/mapping. Page count alone is not enough. For package/CLI changes, check
the wheel and entry point outside the source tree. Do not attach private scans/logs. -->

## Independent review

<!-- Applies only to the exact 40-character head SHA named below; invalid after a relevant later push.
Public repository: record only publishable facts—no internal work orders, session identifiers,
internal links, host names, or local paths. -->

- Base commit (full 40-character SHA):
- Reviewed head (full 40-character SHA):
- Reviewer (harness and model family):
- Independent read-only review: confirmed / not yet confirmed
- Scope:
- Findings (severity, repository-relative location, impact; or "none"):
- Remaining gaps:
- Verdict (`accepted` / `changes requested` / `incomplete`):

## Documentation and acceptance

<!-- Scale this to the change (CONTRIBUTING, "Proportionate acceptance"). -->

- Documentation impact (updated files, or "not affected" with a reason):

- [ ] Relevant issue acceptance criteria are evidenced; partial deliveries are explicitly named.
- [ ] Roadmap, affected architecture/ADRs, and the documentation index are updated or
      justifiably not affected.
- [ ] Known limits, remaining blockers, next step, and post-merge reconciliation are described.

## Risks and rollback

<!-- Concrete impact/rollback for code, data, or operations changes; usually not affected for documentation-only changes. -->
