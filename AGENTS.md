# Project rules

This file is the one entry point for coding agents in this repository (Claude Code, Codex, and
workers they start). CLAUDE.md imports it. [CONTRIBUTING](CONTRIBUTING.md) holds the rules for
pull requests, validation, and documentation that also apply to people.

## Start of a task

1. `git status`, the current branch, and `git worktree list`. Preserve user changes and work on
   a small feature branch.
2. The live issue with its acceptance criteria, and open PRs that touch the same files (`gh`).
   Take the current work from the live issues, not from a hardcoded issue number. A closed
   unmerged PR is not a completed feature.
3. The row of the change map below. Read the contract sources it names, not the whole
   documentation, and distinguish target architecture, prepared instructions, and implemented
   behavior.

That is enough to start. The [roadmap](docs/roadmap.md), the
[architecture reference](docs/architecture.md), and the [documentation index](docs/README.md)
are references for the questions a task raises, not required reading.

## Change map

Paths without a directory are under `src/iceshelf_capture/`. "Strict suite" is
`ICESHELF_CAPTURE_TEST_ISOLATION=strict uv run --no-sync pytest` (add `-n <workers>` for a faster run).

| Change | Start here | Targeted test | Integration check |
| --- | --- | --- | --- |
| Worker protocol: requests, responses, launcher | `worker_protocol.py`, `worker_runner.py`, `_worker.py`; [ADR 0002](docs/decisions/0002-native-work-isolation.md) | `tests/test_worker_protocol.py`, `tests/test_worker_failures.py`, `tests/test_worker_integration.py` | Strict suite; `scripts/isolation-preflight.sh` |
| Native PDF work: render, OCR, zones, ink, text layer, deskew | The `native_*.py` module and `limits.py`; [PDF support](docs/pdf-support.md), [compatibility](docs/compatibility.md) | The module's own test file, `tests/test_pdfium_build_provenance.py`, `tests/test_sandbox.py` | Strict suite; the wheel in a fresh environment with `examples/native_smoke.py` |
| Recognition and its cache | `recognition.py`, `recognition_cache.py`; the store paragraph of the [architecture reference](docs/architecture.md) | `tests/test_recognition_cache_renderer.py`, `tests/test_ocr.py`, `tests/test_ocr_protocol.py` | Strict suite |
| Consumer surface and error codes | [Consumer contract](docs/consumer-contract.md); `core.py`, `errors.py`, `cli_errors.py` | `tests/test_consumer_contract.py`, `tests/test_error_catalogue.py`, `tests/test_error_codes_api.py`, `tests/test_neutral_consumer.py` | The wheel outside the source tree with `examples/neutral_consumer.py` and `examples/error_report_smoke.py` |
| Versioned artifacts: plan, manifest, completion receipt | `models.py`, `models_batch.py`, `execution.py`, `batch_execution.py`, `status.py`, `provenance.py`; [versioned contracts](docs/architecture.md#versioned-contracts) (older readable versions), [versions and compatibility](docs/consumer-contract.md#versions-and-compatibility) | `tests/test_deskew_fit_contract.py`, `tests/test_status_integrity.py`, `tests/test_status_provenance.py`, `tests/test_status.py` | Strict suite; `tests/test_resume_status_agreement.py` |
| Recovery: journal, resume, status | [Recovery](docs/recovery.md); `journal.py`, `resume.py`, `status.py`, `batch_execution.py` | `tests/test_recovery_matrix.py`, `tests/test_resume.py`, `tests/test_status.py`, `tests/test_resume_status_agreement.py` | Strict suite; `tests/test_recovery_restore.py`, `tests/test_recovery_host_state.py` |
| CI: workflows and their scripts | `.github/workflows/`, `scripts/`; the CI amendments of [ADR 0002](docs/decisions/0002-native-work-isolation.md) | `tests/test_ci_workflow.py`, `tests/test_ci_pinned_leg.py`, `tests/test_tessdata_prerequisite.py` | `scripts/check-workflows.sh`; the pull request's Actions run, cited by head commit and job ID |
| Readiness: checks, reasons, `iceshelf-capture readiness` | `readiness.py`, `native_readiness.py`, `models_readiness.py`, `cli_readiness.py`; [consumer contract](docs/consumer-contract.md#readiness) | `tests/test_readiness_contract.py`, `tests/test_readiness_storage.py`, `tests/test_readiness_worker.py`, `tests/test_cli_readiness.py` | Strict suite; the wheel outside the source tree with `iceshelf-capture readiness --json` |
| CLI commands, options, and output | `cli.py` and the command's `cli_*.py`; [CLI guide](docs/cli.md) | `tests/test_cli.py`, `tests/test_cli_batch.py`, `tests/test_cli_error_format.py`, or the command's own test file | The wheel outside the source tree; the command's section of the guide still matches |
| Documentation and templates | [Documentation maintenance](CONTRIBUTING.md#documentation-maintenance); the README stays an overview | None | `scripts/check-docs.sh --self-test` and `scripts/check-docs.sh` |

A change outside these rows starts from the module and the test file of the same name.

## Language

English is the default language of this project. Use English for code identifiers, comments,
docstrings, diagnostics, tests, active documentation, task briefs, knowledge entries, issue
forms, project fields/views, issue titles/bodies, PRs, and commit messages. Preserve existing
identifiers and machine-readable contracts when translating prose. Original source material
and historical quotations may remain in their original language if clearly marked; summarize
them in English where needed. Do not rewrite historical Git commits to change their language.
Chat replies may follow the user's language.

## Scope and boundaries

- An application-independent processing core and CLI for scanning and document processing.
  Iceshelf embeds it through a thin adapter, and another host uses the same supported
  surface ([consumer contract](docs/consumer-contract.md)). The host owns authentication,
  tenant state, jobs, and publication; API/MCP come through adapters later.
- The core does not import Iceshelf, FastAPI, or asyncpg. Its deterministic baseline needs no
  network, credential lookup, database, GPU, or model API.
- Python >=3.12 (the supported window is in [runtime compatibility](docs/compatibility.md)),
  uv, src layout, Pydantic, Typer, and pikepdf. PDFium renders inside workers and is the
  independent test reader; the parent process imports no PDF or imaging library.
- Keep changes small and grounded in an actual requirement. This project has no frontend,
  second database/queue/auth system, or general agent platform.
- No god files: a Python file (source, tests, examples, tools) has at most 500 lines. Split by
  responsibility into focused modules before reaching the limit; CI enforces it.

## Integrity

- Read originals only. Never overwrite existing files or their alias/symlink targets.
- Account for every source-page occurrence explicitly. Page count alone does not prove integrity;
  explicit copies require their own occurrence IDs.
- Bind plans to source hashes, schemas, and output mappings; reject stale or invalid plans.
- Publish success only with a consistent PDF/manifest set and a completion receipt.
- Version and document incompatible schema/CLI changes.
- Use synthetic fixtures. Keep private documents, credentials, prompts, and generated artifacts
  out of Git, general logs, and project knowledge stores.
- Future AI steps produce observations/proposals; application code controls policy and execution.

## Knowledge tools

Source, accepted ADRs, and live GitHub issue/PR state are authoritative. Local aids such as a
code index are optional and never required reading; a worker that cannot reach them is fully
briefed by its issue, the change map, and the files it is given. Never commit their indexes or
caches (for example `.codegraph/`).

An unavailable service does not justify a fabricated success or a silent skip: continue the
work that does not depend on it and report the concrete follow-up. Discover advertised tool
names, schemas, and capabilities instead of inventing commands or substituting a similarly
named integration.

## Agents and assignment

This file is the one rule source for every supported coding agent: agy (Antigravity, Gemini),
Codex, Claude Code, Pi and Mistral Vibe. Claude Code reads it through `CLAUDE.md`, Gemini tools
through `GEMINI.md`; both only import this file and add no rule of their own. Codex, Pi, agy and
Vibe also read `AGENTS.md` directly (agy and Vibe: verify per release).

- Assignment follows the organization contract, `docs/agent-assignment.md` in
  `blackpenguin-labs/.github`: an issue names the harness, the model (exact ID or
  `harness default`), the effort (`low`, `medium`, `high`, `xhigh`; `max` only on the owner's
  request) and the host. The `agent-labels` workflow mirrors harness, effort and host as labels;
  the model stays a form field. The planning tool ("it's a Plan") carries the same four fields;
  where the two disagree, the newer entry wins and the agent says so in its status comment.
- A pull request names harness, model, effort and host of its author. A final review comes from
  a different harness or model family, is read-only, and records the reviewer's harness and
  model family together with the exact 40-character base and reviewed head SHAs. A review
  applies only to the head it names and is invalid after a relevant later push. Because this
  repository is public, the pull request holds only publishable facts: no session identifiers,
  internal links, host names, or local paths.
- A model or effort choice grants no permission and changes none of the rules in this file.

## Agents and roles

One controller (Claude Code or Codex) owns a task: it clarifies it, writes the acceptance
cases before an implementation is handed over, integrates, runs the final checks, and
reports. It may do all of the work itself. When it delegates, for example to worker
sessions:

- An implementer works in its own worktree or writer clone, on a branch from a named base
  commit, within a stated change area. Its brief carries the issue text, the acceptance cases,
  the row of the change map, and the commands it may run. Nothing else is assumed to be
  visible to it.
- A reviewer gets the final commit and its diff, read access to the files, and no production
  data, credentials, or provider tokens. It reports findings and fixes nothing.
- Verify a role's limits instead of assuming them: read the profile or permission
  configuration that is in force, and for a read-only role confirm on a scratch target that a
  write is refused and that the worktree is unchanged afterwards.
- A worker's report is a claim. The controller reads the diff, runs the checks itself, and
  checks every review finding against the code. A review applies only to the exact head commit
  it names and is invalid after a relevant later push; review again after the last relevant
  push of a merge-sensitive change.
- Drafts and exploration may iterate freely in an isolated copy against synthetic fixtures.
  What mutates a PDF, changes isolation, or publishes a result is decided by reviewable code
  and its tests, not by an agent at run time.
- Evaluations of AI proposal changes use synthetic data or data the owner released for that
  purpose. The deterministic core and its tests need no model access. MCP is not built on the
  side; it comes as a thin adapter with its own issue and ADR ([roadmap](docs/roadmap.md)).

## Checks and completion

Use the existing authorized local GitHub environment (`gh`) for issue and pull request work.
No auto-merge, package publication, deployment, new infrastructure, or system-wide installation
is authorized merely by a documentation/task update. A push or a merge needs the owner's
authorization for the task at hand; green CI alone does not give it.

After functional changes, run the relevant checks:

```bash
uv sync --locked
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
ICESHELF_CAPTURE_TEST_ISOLATION=strict uv run --no-sync pytest
uv build
```

For OCR acceptance, run `ICESHELF_CAPTURE_REQUIRE_PREREQUISITES=1 uv run --no-sync pytest -m tessdata -rs`
and inspect the skip reasons. A skipped `tessdata` case is NOT_RUN, not evidence of acceptance.

For package/CLI changes, also install the wheel into a fresh environment and invoke the entry
point outside the source tree. For workflow changes, run `scripts/check-workflows.sh`. For
prose/template changes, run `scripts/check-docs.sh` (offline links, anchors, YAML/JSON syntax)
and review the content; avoid artificial runtime tests.

Report PASS/FAIL/NOT_RUN with actual evidence and reasons, bound to the commit the result was
produced on. A test that was written or described and a test that was executed are separate
pieces of evidence. A skipped check is NOT_RUN.

Decisions go into ADRs and progress into issues; update the roadmap and the affected
documents in the same change. Documentation authority, change triggers, and proportionate
acceptance are defined in [CONTRIBUTING](CONTRIBUTING.md#documentation-maintenance). Done
requires verified acceptance and integration.
