# Documentation index

This page maps the documentation in this branch to the questions it answers. It links
canonical documents instead of repeating their contracts or issue status. Which document is
authoritative for what, and when to update it, is defined in
[CONTRIBUTING](../CONTRIBUTING.md#documentation-maintenance).

**Current work:** the live state is in the repository's issues. Open pull requests may propose
changes that main does not have yet. This index lists only files that are in this branch.

## Status of a document

| Status | Meaning | Where |
| --- | --- | --- |
| Current | Describes main today; update it when the behavior or rule changes | Guides, reference, policies |
| Decision | Accepted architectural rationale; superseded only by a newer ADR | `docs/decisions/` |

## Use the CLI

| Question | Document |
| --- | --- |
| What the package is, and the first plan/Apply | [README](../README.md#quickstart) |
| Every command by task, with its rules | [CLI guide](cli.md) |
| Split pages from several inputs into several outputs | [CLI guide: Split and Merge](cli.md#split-and-merge) |
| Check a run, resume after an interruption | [CLI guide: Status and resume](cli.md#status-and-resume) |
| Measure storage growth, understand ownership and retention holds | [Storage lifecycle](storage-lifecycle.md) |
| Spool intake and the scanner hand-over (promoter, eSCL pull) | [CLI guide: Spool intake](cli.md#spool-intake) |
| Producer contract, eSCL capability/profile matrix, and simulator conformance (#191) | [Producer conformance](producer-conformance.md) |
| Codes, zones, OCR, proposals, and the searchable derivative | [CLI guide: Recognition](cli.md#recognition-ocr-and-geometry) |
| Input and worker limits, and what the current release does and does not do | [CLI guide: Limits and scope](cli.md#limits-and-scope) |
| Run strict isolation in a container | [Deployment isolation](deployment-isolation.md) |
| Synthetic example input | [examples/make_sample.py](../examples/make_sample.py) |
| Check that an installed wheel can render (ink, page image, OCR) | [examples/native_smoke.py](../examples/native_smoke.py) |

## Embed in an application

| Question | Document |
| --- | --- |
| Supported imports and commands, ownership, lifecycle, outcomes of a run, and the stable error codes | [Consumer contract](consumer-contract.md) |
| Which step makes which state durable, what a crash leaves, restore, upgrade, and what was not exercised | [Recovery across the consumer boundary](recovery.md) |
| A complete host that is not Iceshelf | [examples/neutral_consumer.py](../examples/neutral_consumer.py) |
| Supported Python, native dependency, and isolation combinations, with their evidence | [Runtime compatibility](compatibility.md) |
| Locked runtime dependencies, native tools, handover wheel contents, and third-party licenses | [License and dependency inventory](native-licenses.md) |
| Roll out a new Capture wheel, roll back to a previous wheel, release record template, known limits, human review path, and #25 `NOT_RUN` items | [Capture rollout and rollback runbook](rollout.md) |
| Why the boundary is where it is | [ADR 0001](decisions/0001-core-and-runtime.md), [ADR 0003](decisions/0003-smartpaper-ng-integration.md) |

## Reference and architecture

| Question | Document |
| --- | --- |
| System boundaries and versioned contracts (plan, manifest, completion, layout) | [Architecture](architecture.md#versioned-contracts) |
| Multi-input composition and group completion | [Architecture: plan/3](architecture.md#layout1--plan3-composition-s1b2) |
| Deskew as a planned, verified, lossless transformation | [Architecture: deskew](architecture.md#deskew-as-a-planned-verified-lossless-vector-transformation-12b) |
| Which PDF feature is kept, removed with a record, or rejected under which operation, and what is not verified | [PDF support matrix](pdf-support.md) |
| Run journal, resume, and `iceshelf-capture status` | [Architecture: run journal](architecture.md#run-journal-and-resume-s1b3) |
| Native worker sandbox and its limits | [Architecture: process boundary](architecture.md#native-process-boundary-s2a--adr-0002) |
| Synthetic test corpus and label schema `corpus-labels/1` | [Corpus](../corpus/README.md) |
| Blank-page rule in proposals | [Architecture: blank pages](architecture.md#blank-pages-in-proposals-145) |
| AI document boundaries and their evidence | [Architecture: AI document boundaries](architecture.md#ai-document-boundaries-68) |
| Target scope beyond the current release | [Architecture: target scope](architecture.md#target-scope) |

## Decisions

| Decision | Status |
| --- | --- |
| [ADR 0001](decisions/0001-core-and-runtime.md): standalone core, integrated target runtime | Accepted |
| [ADR 0002](decisions/0002-native-work-isolation.md): sandboxed child processes for native PDF work | Accepted |
| [ADR 0003](decisions/0003-smartpaper-ng-integration.md): pinned wheel and scan lane in Iceshelf | Accepted |
| [ADR 0004](decisions/0004-pilot-operating-profile.md): pilot operating profile (device class, volume, host, no external providers, output and input scope) | Accepted, condensed for publication |
| [ADR 0005](decisions/0005-license-and-distribution.md): proprietary license, internal distribution only | Superseded by ADR 0006 |
| [ADR 0006](decisions/0006-public-release-as-iceshelf-capture.md): public release as iceshelf-capture, Apache-2.0 | Accepted |

## Contribute and maintain

| Question | Document |
| --- | --- |
| Issues, priorities, status, pull requests, validation, documentation upkeep | [CONTRIBUTING](../CONTRIBUTING.md) |
| Rules for coding agents | [AGENTS.md](../AGENTS.md); Claude Code starts at [CLAUDE.md](../CLAUDE.md), Gemini tools at [GEMINI.md](../GEMINI.md) |
| Report a vulnerability | [Security policy](../SECURITY.md) |
| Agnostic target, delivery stages and dependencies | [Roadmap](roadmap.md) |
| PR description fields | [PR template](../.github/pull_request_template.md) |
| Check links, anchors, and YAML/JSON syntax | `scripts/check-docs.sh`, see [CONTRIBUTING](../CONTRIBUTING.md#documentation-check) |
