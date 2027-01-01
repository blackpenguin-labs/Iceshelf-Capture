# Contributing and project maintenance

Issues are welcome: bug reports, questions, and proposals through the issue forms. External
pull requests are not accepted yet; the maintainers will say here when that changes. Security
issues go through private vulnerability reporting, see [SECURITY.md](SECURITY.md).

Product direction is in the [roadmap](docs/roadmap.md). Read AGENTS.md and the affected
contracts before editing; these rules also apply to coding agents. The
[documentation index](docs/README.md) lists the current documents and decisions.

## Language

English is the project language for code, active documentation, issues, templates, PRs, and
new commits. Preserve machine-readable identifiers and technical meaning when translating.

## Issues and priorities

Four issue forms cover bugs, implementation tasks, evaluations, and decisions. Do not reference
unverified labels or assignees.

A ready task defines its problem/goal, boundaries, dependencies, testable acceptance, and the
smallest useful validation. Split larger future integration work before implementation. Check
for duplicates and related roadmap work first. Keep private documents, personal data,
credentials, and raw prompts out of issues, PRs, and general logs.

The task form's `Agent brief` records the work type, permitted write areas, dependencies, and
blocking state. For automatic intake of an implementation task, replace `Write areas: none`
with specific repository-relative paths separated by spaces, list prerequisite issues in this
repository as `#n` or use `Dependencies: none`, and use `Blocked: no` once work can proceed.
If work must wait, use `Blocked: yes` and explain why in `Dependencies and open decisions`.
The owner triages bug reports.

Select the highest applicable `Risk` class. Only `no schema or CLI contract change` is
eligible for automatic intake, and the owner decides on the other classes.

- `no schema or CLI contract change` applies when the supported imports, commands, exit codes,
  error codes, and versioned artifacts stay as they are.
- `compatible contract change` applies when a contract grows and existing consumers and stored
  artifacts keep working without changes.
- `breaking contract change` applies when a consumer, stored artifact, or script must change,
  requiring a version and a migration note.
- `destructive (deletion, host, data)` applies when the task deletes data or files outside its
  own work or changes a host.

Priorities: P1 = necessary next core/integration work, P2 = planned extension or targeted
decision, P3 = optional/later extension. These are relative planning priorities, not incident
severity.

Link hard dependencies with actual issue numbers. A closed unmerged PR is not a completed
feature. Resolve conflicting summaries against code, issue/PR state, and evidence.

## Pull requests and validation

Use small branches from the relevant integrated baseline and preserve existing work.
Use Closes #N only for complete deliveries; use Refs #N for partial progress and leave
outstanding acceptance visible. Explain the trigger and resulting behavior, affected contracts,
actual validation, limits, and next step. Update code and its documentation together.
Keep every Python file at or below 500 lines; split by responsibility instead of growing a
module or test file past that limit (CI step "Python file size limit").
Do not add ruff `per-file-ignores` without a comment that names the rule's concrete false
positive; remove an ignore once `ruff check --isolated --select <rule>` passes without it.

For functional changes, use meaningful success/error/integrity cases. Check PDF content and
page provenance independently; page counts alone are insufficient. Package/CLI changes require
the clean wheel/entry-point smoke check outside the source tree. Prose/template-only changes
need focused content/link/syntax checks rather than artificial runtime tests.
Report PASS/FAIL/NOT_RUN honestly with evidence or a reason.

Record an independent read-only review in the pull request template's "Independent review"
section with full 40-character base and head SHAs, naming the reviewer's harness and model
family. A review applies only to the exact head it names and is invalid after a relevant later
push. Because this repository is public, keep internal work orders, session identifiers,
internal links, host names, and local paths out of pull requests and review records.

### CI checks and evidence

CI runs on GitHub-hosted Ubuntu 24.04 runners across three workflows (`ci.yml`, `docs.yml`,
`secrets.yml`). `scope`, `fast`, `core`, `isolation-preflight`, `docs`, and
`Secret scan (gitleaks)` are the six required checks of the ruleset on `main`. The secret scan
(`.github/workflows/secrets.yml`) runs gitleaks over the whole history with the rules in
`.gitleaks.toml`; a real finding is rotated, and only a reviewed synthetic test value gets an
allowlist entry, by rule, file, and exact value. `isolation-container` checks strict isolation in
the documented container setup and reports one check per container base (`ubuntu:24.04`,
`debian:13`). `fast` runs ruff, `scripts/check-workflows.sh`, and a short list of contract tests
that start no worker and need no OCR data or model, among them every test that reads a
documentation file. It waits for no other job and runs on every non-draft change.

`core` is an aggregator (`if: always()`), not the strict suite itself: it runs no tests of its
own. On a code run it passes only when `scope`, all four `core-tests` shards (the strict suite),
`core-checks` (file size limit, lint, OCR evaluation, and wheel smokes), and all four
`core-floors` shards (the strict suite and the examples against the installed wheel with the
lowest admitted direct dependencies) succeeded. On a
documentation-only run `core` still executes and passes because `scope` succeeded with
`code=false` and `core-tests`, `core-checks`, and `core-floors` were skipped; a green `core` on a
documentation-only run is therefore not evidence of executed native or strict tests. On a draft
pull request `core` fails on purpose (#26) so no green `core` is left behind for the ready run's
head; mark the PR "Ready for review" to start the full run.

| Run kind | Executes | Passes by skip | Evidence to cite |
| --- | --- | --- | --- |
| Draft PR | `Secret scan (gitleaks)`, `core` (fails on purpose, #26) | `scope`, `fast`, `core-tests` (4 shards), `core-checks`, `core-floors` (4 shards), `isolation-preflight`, `isolation-container` (2 legs), `handoff-wheel`, `docs` | None; mark "Ready for review" to run CI. |
| Documentation-only (`scope` outputs `code=false`) | `scope`, `fast`, `core` (aggregator; passes on skip of `core-tests`, `core-checks`, and `core-floors`), `handoff-wheel`, `docs`, `Secret scan (gitleaks)` | `core-tests` (4 shards), `core-checks`, `core-floors` (4 shards), `isolation-preflight`, `isolation-container` (2 legs) | `scope` (`code=false`), `fast`, `docs`, `Secret scan (gitleaks)` with head commit and run/job IDs. Never cite `core` or `isolation-preflight` as executed native or strict tests. |
| Code (`scope` outputs `code=true`, failed `scope`, unknown base, or `workflow_dispatch`) | `scope`, `fast`, `core-tests` (4 shards), `core-checks`, `core-floors` (4 shards), `core` (aggregator), `isolation-preflight`, `isolation-container` (2 legs), `handoff-wheel`, `docs`, `Secret scan (gitleaks)` | None | All six required checks (`scope`, `fast`, `core`, `isolation-preflight`, `docs`, `Secret scan (gitleaks)`) plus `isolation-container`, with head commit and run/job IDs. |
| Release (merged `main` commit for a handover wheel; version bump in `pyproject.toml` sets `code=true`) | Same as Code: `scope`, `fast`, `core-tests` (4 shards), `core-checks`, `core-floors` (4 shards), `core` (aggregator), `isolation-preflight`, `isolation-container` (2 legs), `handoff-wheel`, `docs`, `Secret scan (gitleaks)` | None | All six required checks on `source_commit` (`scope` with `code=true`, `fast`, `core` backed by executed `core-tests`, `core-checks`, and `core-floors`, `isolation-preflight`, `docs`, `Secret scan (gitleaks)`) and the digest of `handoff-wheel` in the [release record](docs/rollout.md#3-release-record-template-capture-side). |

Documentation means `docs/`, `openwiki/`, `AGENTS.md`, `CLAUDE.md`, `CONTRIBUTING.md`,
`SECURITY.md`, `.github/ISSUE_TEMPLATE/`, and `.github/pull_request_template.md`. `README.md` is
the package's readme and becomes wheel metadata, so a change to it runs every job, as does a
change to any other path, an unknown base, or a failed `scope` job. A new test that reads a
documentation file belongs in the `fast` list; `tests/test_ci_workflow.py` fails for a test file
that joins a path under `docs/` and is missing there. After a workflow change, run
`scripts/check-workflows.sh` (pinned, checksum-verified actionlint, cached under
`~/.cache/iceshelf-capture/`; set `ACTIONLINT` to use another binary) and
`uv run --no-sync pytest tests/test_ci_workflow.py tests/test_ci_core_shards.py
tests/test_ci_pinned_leg.py tests/test_ci_floors_leg.py`, which runs the scope rule against synthetic changes of every path class.

Tests use synthetic PDFs and default to `limits-only` workers locally; CI runs them with
`ICESHELF_CAPTURE_TEST_ISOLATION=strict`. Hosts without bubblewrap or user namespaces skip the sandbox
tests locally, while CI fails instead; `scripts/isolation-preflight.sh` checks the
prerequisites. The OCR, orientation, deskew, and text-layer tests additionally need Tesseract
with `deu`, `eng`, and `osd` language data plus `pdf.ttf`, from the Ubuntu packages
`tesseract-ocr`, `tesseract-ocr-deu`, `tesseract-ocr-eng`, and `tesseract-ocr-osd`; without
them those files skip locally (the reason names the missing files) and fail on CI, and the
preflight reports them. Real fault-injection process tests explicitly exercise `limits-only`.
PDFium independently checks content, order, and rotation. CI also installs the wheel into
fresh environments outside the source tree and runs the example smokes there.

The strict integration command is `ICESHELF_CAPTURE_TEST_ISOLATION=strict uv run --no-sync pytest`.
For OCR acceptance, run `ICESHELF_CAPTURE_REQUIRE_PREREQUISITES=1 uv run --no-sync pytest -m tessdata -rs`
and inspect the skip reasons. The switch makes missing host prerequisites fail locally; a skipped
`tessdata` case is NOT_RUN, not evidence of acceptance. Without the switch, local development
can still skip missing prerequisites.

The suite runs sequentially by default. For a faster full
run, `pytest-xdist` is in the dev group: pass `-n <workers>` with no more workers than the
CPUs you can spare, since every strict test starts bubblewrap sandboxes. CI derives the
count from its container's CPU quota, at most 4. Tests must not depend on timing:
wait for an event or poll with a generous deadline instead of sleeping or asserting short
wall-clock bounds, use a controlled clock where the code reads one, and keep scratch files
under `tmp_path`.

Keep branch-only information distinguishable from integrated main. Record pending post-merge
reconciliation, with its trigger, in the issue.

## Documentation maintenance

### Authoritative locations

Each kind of information has one authority. Other places link to it instead of copying it;
when they disagree, the authority wins and the copy is corrected.

| Information | Authority |
| --- | --- |
| Current behavior and machine-readable contracts | Source, meaningful tests, and the maintained references: [CLI guide](docs/cli.md), [consumer contract](docs/consumer-contract.md), [architecture](docs/architecture.md), [PDF support matrix](docs/pdf-support.md), [runtime compatibility](docs/compatibility.md), and [recovery](docs/recovery.md) |
| What the package is, the first run, and where each topic lives | [README](README.md), an overview that links to the references and repeats none of them |
| Accepted architectural rationale | [ADRs](docs/decisions/), with status and supersession |
| Task acceptance, progress, and priority | Live GitHub issues and PRs |
| Product direction and delivery dependencies | [Roadmap](docs/roadmap.md) |

Decisions go into ADRs and progress into issues. Entry points (README, AGENTS.md, CLAUDE.md,
GEMINI.md) point to the live issues for the current work instead of naming a next issue. The
README stays an overview: it holds no command reference, contract detail, limit, or delivery history.
Material of that kind goes to its reference under `docs/` and gets at most one line and a link
in the README. The [documentation index](docs/README.md) defines the document states (current,
decision). A design from an open PR is described as proposed until it is merged.

### Change triggers

| Change | Update in the same PR |
| --- | --- |
| CLI, schema, or other contract | The [CLI guide](docs/cli.md) and its examples, the [consumer contract](docs/consumer-contract.md) when the supported surface or an error code changes, the architecture reference, and a compatibility/migration note for incompatible changes. The README only when the overview or the first run changes |
| Architecture or boundary | The architecture section; a new or superseding ADR when the accepted rationale changes |
| Contribution, review, or agent workflow | This file for the rule; AGENTS.md for agent operation and the change map (a new contract area gets a row); the PR template when its fields change |
| New, moved, or completed document | The [documentation index](docs/README.md) |
| Merge or issue closure | The roadmap, and any entry-point text that would now be stale |

Small changes do not need an ADR, and issue state is not duplicated into Markdown or JSON.

### Proportionate acceptance

The PR template's documentation-impact field names the updated files or gives a short reason
why documentation is not affected.

| Change | Documentation | Checks |
| --- | --- | --- |
| Typo or wording | The file itself | Documentation check |
| Documentation or policy | Affected documents and the index | Documentation check |
| Functional | Per the change triggers | Functional checks above and the documentation check |

Post-merge reconciliation (roadmap, stale entry-point text) is part of done. When it cannot
happen in the PR, the issue names the action, its trigger, and its owner.

### Documentation check

`scripts/check-docs.sh` checks every tracked or new, non-ignored Markdown file offline with a
pinned [lychee](https://github.com/lycheeverse/lychee): relative link targets, `#heading`
fragments in Markdown targets (GitHub-style anchors, including `-1` suffixes for repeated
headings, and HTML `id` anchors), and reference-style links. Links in code spans and fenced
blocks are examples, not links. It also parses every tracked or new YAML/JSON file (syntax
only, no schema). It fails with a nonzero exit and names the source file and the failing target.
`scripts/check-docs.sh --self-test` proves that the fixtures under
`scripts/docs-check-fixtures/` are accepted or rejected as expected; the main check skips them.

Not checked: web and mail links (offline mode), and fragments on non-Markdown targets such as
`file.py#L10`, where only the file must exist. Root-relative links (`/docs/...`) fail; use
relative links. Closed issues and historical statements are legitimate and are not checked
against live GitHub; review stale guidance during the change instead.

The check needs bash, git, curl, tar, sha256sum, and uv. On first use it downloads lychee
(checksum-verified, Linux x86_64/aarch64, cached under `~/.cache/iceshelf-capture/`) and
PyYAML; set `LYCHEE` to use another lychee binary. It needs no PDF stack, model API, private
data, or write token. The separate `Docs` workflow runs it on every pull request and on main.

Green CI alone does not authorize merge, publication, or deployment. Review findings, acceptance,
and the current task authorization still apply.
