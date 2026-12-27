# ADR 0002: Isolate native PDF work in sandboxed child processes

Status: accepted, 2026-10-21 (owner followed the recommendations of the S2a isolation
design). Issue: #10.

Native PDF/image parsing currently runs inside the CLI process. Before untrusted uploads,
parser work must not reach credentials, sockets, unrelated files, or the network, and must
stay within enforced time, memory, and size limits. Failures must never produce `COMPLETE`.

Decisions:

1. **Strict mode is the default and fails closed.** Native work runs in a child process
   started through bubblewrap (user, network, mount, PID, and IPC namespaces; read-only
   allowlisted runtime paths) with resource limits (`setrlimit`) and a seccomp filter applied
   through libseccomp via `ctypes`. bubblewrap and libseccomp are required system
   prerequisites for strict mode; no new Python runtime dependency is added. If either is
   missing or the kernel denies namespaces, processing stops with `ISOLATION_UNAVAILABLE`.
2. **`--isolation=limits-only` exists for trusted local input only.** It must be selected
   explicitly, applies resource limits, environment scrubbing, and closed file descriptors
   without namespaces or seccomp, prints a warning on stderr, and is recorded in the manifest
   engine metadata as weaker assurance. It does not satisfy the #10 acceptance for
   untrusted input.
3. **Initial limits** are the proposed defaults (CPU 30/31 s, wall 60 s per child and 180 s per
   Apply, address space 1 GiB, file size 256 MiB, 64 open files, no core dumps, 128 MiB /
   1,000 pages input). They are revisited against the corpus (#4) and target hardware (#20).
4. **CI verifies prerequisites first.** A preflight job on `ubuntu-latest` installs and probes
   bubblewrap, unprivileged namespaces, network denial, and libseccomp before strict-mode
   tests depend on them. Strict-mode tests fail rather than skip in CI when prerequisites are
   missing; local hosts without them may skip with an explicit reason.

Consequences: the parent keeps validation, hashing, manifest construction, and publication;
the child performs every PDF open, parse, transform, and structural check, and output
verification runs in a fresh child. The package stays importable and testable without
SmartPaper. Linux is the supported platform for strict mode; other platforms can use only
`limits-only` until a separate decision.

Host prerequisite found by the preflight (2026-10-21): Ubuntu 24.04+ (including
`ubuntu-latest` runners) sets `kernel.apparmor_restrict_unprivileged_userns=1`, which gives
bubblewrap a user namespace without capabilities (`loopback: Failed RTM_NEWADDR`). Such hosts
need an AppArmor profile granting `userns` to `/usr/bin/bwrap` only; CI installs one. The
restriction is not disabled host-wide. Arch/CachyOS workstations work without changes.

Containers (2026-10-21): Docker's defaults make strict mode fail closed. Deployments need a
seccomp profile that adds only bubblewrap's namespace calls, `systempaths=unconfined`, and on
AppArmor hosts the narrow `spcap-worker` profile; `apparmor=unconfined` does not work on
Ubuntu. Requirements, evidence, and the CI job are in
[deployment isolation](../deployment-isolation.md).

Amendment (2026-10-25, #42): the container seccomp grant is narrowed to the recorded
bubblewrap calls (`clone` with exactly its namespace set, `unshare(CLONE_NEWUSER)`, `mount`,
`umount2`, `pivot_root`); `setns` is denied and `clone3` returns `ENOSYS`. A CI probe shows
other namespace calls from the outer process fail. `spcap-worker` is required for production on
AppArmor hosts. Residual risk: every process in the container, including the outer worker with
database credentials, can still create user namespaces with bubblewrap's set and call `mount`;
on hosts without AppArmor nothing narrows mount targets, so those hosts are not production
targets without an equivalent LSM profile.

Amendment (2026-10-25, CI runner): the account's included GitHub-hosted minutes ran out, so
the jobs `core`, `isolation-preflight`, and `docs` run on the self-hosted label `capture-ci`
(a self-hosted runner container: Ubuntu 24.04 with bubblewrap 0.9, libseccomp, and
Tesseract preinstalled). The preflight now probes that runner container instead
of an `ubuntu-latest` VM; strict-mode tests still fail rather than skip when it lacks the
prerequisites. The runner container uses a seccomp profile with bubblewrap's namespace sets,
`systempaths=unconfined`, and `apparmor=unconfined`. That is acceptable for CI, not for a
deployment: on the Ubuntu 26.04 runner host the shipped `bwrap-userns-restrict` profile grants
`userns` to `/usr/bin/bwrap` (on the Ubuntu 24.04 hosted runners `apparmor=unconfined` did not
work), and the CI container holds no document data. Deployments keep the requirements in
[deployment isolation](../deployment-isolation.md). `isolation-container` stays on
`ubuntu-latest`, because it needs a Docker daemon and `sudo apparmor_parser`;
`scripts/ci-install-isolation.sh` remains the provisioning step for hosted Ubuntu runners.

Amendment (2026-10-27, #70 and #64): bubblewrap 0.12 binds the outer `/proc` onto `/proc` of
its private setup root, which `spcap-worker` denied, so strict mode failed closed under the
profile with Debian 13's bubblewrap. The profile now allows exactly that bind and keeps
denying the outer `/proc` and `/sys` as a source for any target in the sandbox. It also denies
reads of the paths Docker masks by default under any path prefix (so repeated pivots or nested
rbinds cannot bypass them), which `systempaths=unconfined` lifts, limits `pivot_root` to
bubblewrap's two pivots, and narrows `capability` to what bubblewrap uses in its user namespace. Supported and verified: bubblewrap
0.9.0, 0.11.1, and 0.12.0 under `spcap-worker` on the Ubuntu 26.04 host; a probe
(`deploy/container/apparmor_probe.py`) checks the denials against the control profile
`apparmor-spcap-control` (unconfined plus `userns`). The
GitHub-hosted `isolation-container` job runs it for Ubuntu 24.04 and Debian 13 once hosted
runners start again (blocked by billing since 2026-10-26).

Amendment (2026-10-28, #83): two `core` jobs on the shared `capture-ci` host (two runners, or a
runner plus another full suite on the same host) pushed the strict suite past its 25-minute
timeout; a lone run takes about 16 minutes. `core` now has the job-level concurrency group
`capture-ci-core` with `cancel-in-progress: false` and `queue: max`, so only one `core` job runs
at a time and later runs wait in order instead of replacing each other. The timeout is
30 minutes. Other full suites on the same host are outside this group and can still slow a
`core` run.

Amendment (2026-10-31, #98): `core` runs the strict suite with `pytest-xdist`. The worker
count comes from the container's cgroup CPU quota, capped at 4, and every worker still runs
strict. The timeout is 25 minutes: a run on the 4-CPU runner takes about 6 minutes,
and one on the 2-CPU runner about 20. A change under `docs/` alone
skips `core` through a `scope` job; an unknown base or a failed check still runs it.
Missing Tesseract data fails the marked tests under `CI=true` (#110).

Amendment (2026-10-31, #117): the timeout is 35 minutes. The merge run of PR #113 took
19:53 on the 2-CPU runner, and the shared hosts have been up to 1.6 times slower under
load. The owner chose a longer timeout over raising that runner's limits or restricting
`capture-ci` to the faster runner, which now has 4 CPU and 8 GiB.

Amendment (2026-10-31, #92): with hosted runners blocked, `isolation-container` failed after
three seconds on every run, so every "Core and CLI" run was red and a real regression was not
visible. Owner decision: the job is conditional. It runs on `workflow_dispatch` or when the
repository variable `ISOLATION_CONTAINER` is `'true'`, and is otherwise skipped. `scope`, `core`,
`isolation-preflight`, and `docs` are the required checks of the branch protection on `main`
for every PR; `core` stays skipped for docs-only changes (#98). Routine PRs therefore carry no container evidence for the AppArmor and
seccomp profiles; it comes from a dispatched run once hosted runners start again, or from a
documented manual run of the job's steps on an AppArmor host. The profiles are unchanged (#42).

Amendment (2026-10-31, #103): such a manual run took place on an AppArmor host (Ubuntu 26.04,
Docker 29.9) at `5c570d8`. Every step of the `isolation-container` job passed for
`ubuntu:24.04` (bubblewrap 0.9.0) and `debian:13` (0.12.0) under the test profile names
`spcap-worker-next` and `spcap-control-next`.

Amendment (2026-11-10, `core` probes its own runner): the label `capture-ci` selects a pool,
not a machine. In the nine most recent runs in which `core` ran (42685383532 to 42894434962),
`core` and `isolation-preflight` ran under different runner registrations every time, and in
seven of them under different runner name prefixes; the two prefixes are the runner with two
xdist workers and the one with four. The workflow comment that the separate check "probes
exactly that environment" was therefore wrong. `core` now runs
`scripts/isolation-preflight.sh` itself, directly after the checkout and before uv, Python, or
any dependency is installed. A failed probe fails the job at that step; no step of `core`
carries an `if` or `continue-on-error`, so none of the later steps starts.
`isolation-preflight` stays a required check under its name: it reports the pool's
prerequisites on every change, including a docs-only change that skips `core`.
`tests/test_ci_workflow.py` pins the order, the absence of step conditions, and that a probe
which cannot build the sandbox exits non-zero.

Amendment (2026-11-10, `fast`): a fifth job, `fast`, reports ruff, the workflow check
(`scripts/check-workflows.sh`), and a short list of contract tests on the `capture-ci` pool.
It is an early signal and not a required check; the four required checks, their names, the
condition and queue of `core`, and the branch rule are unchanged. Its tests start no worker,
so it sets no `SPCAP_TEST_ISOLATION` and proves nothing about isolation. It has its own
concurrency group per pull request and cancels only its own older run. It takes a runner of
the pool for the length of a checkout, a locked `uv sync`, and about one second of checks.

Amendment (2026-11-19, #198): the Python preflight compares the caller's worker module
locations with the isolated interpreter's locations under the existing read-only binds.
An installation that resolves a different copy or misses a required module fails before a
document job starts. The [installation guidance](../compatibility.md#python-installation-for-strict-workers)
describes the supported layout and the fixed diagnostic.

Amendment (2026-12-07, GitHub-hosted runners): this repository has no self-hosted runner, and
[ADR 0006](0006-public-release-as-iceshelf-capture.md) (decision 4) allows GitHub-hosted runners
only. Every job of `ci.yml` and `docs.yml` runs on `ubuntu-24.04`; the label `capture-ci` and
its actionlint configuration are gone. Ubuntu 24.04 keeps
`kernel.apparmor_restrict_unprivileged_userns=1`, so `core` and `isolation-preflight` provision
their VM with `scripts/ci-install-isolation.sh`: bubblewrap, libseccomp, Tesseract with `deu`,
`eng`, and `osd`, and the AppArmor profile from the host prerequisite above, which grants
`userns` to `/usr/bin/bwrap` and to no other program. The sysctl stays set, so every other
program on the runner keeps the restriction, and the sandbox itself (namespaces,
`--disable-userns`, dropped capabilities, seccomp) is unchanged. `core` runs the provisioning
step and then `scripts/isolation-preflight.sh` before uv, Python, or any dependency is
installed: each job gets a VM of its own, so the separate `isolation-preflight` check says
nothing about the runner of `core`. Strict-mode tests still fail rather than skip under
`CI=true`. The queue `capture-ci-core` (#83) only kept two strict suites off the shared host and
is removed; `fast` keeps its group per pull request under the name `ci-fast-`. The xdist worker
count is the VM's CPU count, at most 4. The condition on `isolation-container` (#92) is lifted,
because its cause, hosted runners that did not start for the archive, does not hold here: the
job runs on every push and pull request again, so each pull request carries the container
evidence for the AppArmor and seccomp profiles. While the repository is private, every run
counts against the organization's included Actions minutes. Measured on the first hosted run
(47848093274): the VM has 2 CPUs and runs 2 workers, provisioning takes about 15 seconds, the
strict suite 26:45 for 3739 tests, and each `isolation-container` leg about a minute. The
timeouts are 45 minutes for `core`, 5 for `isolation-preflight`, and 10 for
`isolation-container`.

Amendment (2026-12-07, #11, documentation-only changes): this supersedes the statements that
`isolation-preflight` reports on every change (amendment of 2026-11-10) and that `fast` is not a
required check (amendment of 2026-11-10, `fast`). A change counts as documentation-only when
every changed path is under `docs/` or `openwiki/`, is `AGENTS.md`, `CLAUDE.md`,
`CONTRIBUTING.md`, or `SECURITY.md` in the repository root, or is an issue or pull request
template under `.github/` (owner decision 2026-12-07). `README.md` stays code, because it is the
package's readme and becomes wheel metadata; so does the rest of `.github/`. For such a change,
`isolation-preflight` and `isolation-container` are skipped like `core`: both need `scope` and
carry its condition, so a failed `scope` job still runs them, and a job skipped by its condition
reports success to a required check. A documentation-only change changes neither the sandbox,
its profiles, nor any code a worker runs, so it needs no isolation evidence. `fast` becomes a
required check (owner decision 2026-12-07). It holds every contract test that reads a
documentation file (`tests/test_consumer_contract.py`, `tests/test_error_catalogue.py`,
`tests/test_license_inventory.py`, `tests/test_readiness_contract.py`), so a documentation-only
change cannot break them while `core` is skipped; `tests/test_ci_workflow.py` fails for a test
file that joins a path under `docs/` and is missing from that list. The required checks of the
ruleset on `main` are `scope`, `fast`, `core`, `isolation-preflight`, and `docs` (#8).

Amendment (2026-12-08, secret scan): `.github/workflows/secrets.yml` adds the job `secrets`,
which reports as `Secret scan (gitleaks)` and runs on `ubuntu-24.04` like every other job. It
scans the whole history with gitleaks and the rules in `.gitleaks.toml`, runs on every change,
documentation included, and becomes the sixth required check of the ruleset on `main`.

Amendment (2026-12-08, agent labels): `.github/workflows/agent-labels.yml` calls the
organization's reusable workflow `agent-labels` from `blackpenguin-labs/.github`, pinned to a
commit because that repository has no release tags. It runs only on issue events, on a
GitHub-hosted runner, checks out nothing, and holds only `issues: write`: it sets the
`harness:*`, `effort:*`, and `host:*` labels from the agent assignment section that every issue
form now ends with. It is no pull request check and not part of the ruleset on `main`.
`tests/test_ci_workflow.py` exempts such callers from the action and checkout rules and checks
their pin instead.

Amendment (2026-12-10, SPCAP-3, documentation scope): the documentation-only allowlist is
exactly `docs/**`, `openwiki/**`, `AGENTS.md`, `CLAUDE.md`, `CONTRIBUTING.md`, `SECURITY.md`,
`.github/ISSUE_TEMPLATE/**`, and `.github/pull_request_template.md`. `GEMINI.md`, like any
unlisted path, runs the backend jobs. This clarifies the documentation-only amendment of
2026-12-07; its conditions and required-check set remain unchanged. `scope`, `fast`, and
`docs` run for documentation-only changes, alongside the separate secret scan. The license
inventory contract in `fast` includes negative cases for a documentation edit that removes a
runtime package or changes its documented version. Hosted run and job IDs remain acceptance
evidence to collect in the pull request; this amendment does not configure repository rules.

Amendment (2026-12-12, #30, strict suite in shards): the strict suite took 868 s of the 949 s of
`core` (run 48978444623, job 150645341478), and every other job finished in under a minute. The
matrix job `core-tests` now runs it in four shards, each on a GitHub-hosted VM of its own that
provisions and probes its runner exactly as `core` did, with `ICESHELF_CAPTURE_TEST_SHARD=<n>/4`.
`tests/shard_selection.py` assigns every collected test by the CRC-32 of its node ID, so the
shards are disjoint and together hold the whole suite; an invalid value stops pytest with a
usage error. The job `core-checks` runs the remaining steps of the former `core` beside them
(file size limit, lint, OCR evaluation, wheel, fresh installations, pinned pypdfium2 leg). `core`
keeps its name as the required check and runs no code: it passes only when `scope`, every shard,
and `core-checks` succeeded, or when `scope` found a documentation-only change and both were
skipped; any other result, a cancellation included, fails it. Strict isolation, the scope rule,
and the required-check set of the ruleset on `main` are unchanged. The repository is public, so
the additional hosted jobs cost no runner minutes.

Amendment (2026-12-13, #26, draft pull requests): `ci.yml` and `docs.yml` run on the pull
request types `opened`, `synchronize`, `reopened`, and `ready_for_review`, and every job of both
except `core` carries the condition
`github.event_name != 'pull_request' || !github.event.pull_request.draft`. A draft therefore runs
no real work: those jobs are skipped by their condition and report success, and "Ready for
review" starts the full run on the same head. The gated jobs keep the condition in front of the
scope rule, so a skipped `scope` cannot start them. `core` keeps `always()` and fails on a draft
on purpose: GitHub creates the ready run's `core` check only when its shards finish, and until
then the head's latest `core` result is the draft's. Observed on PR #32: with a skipped draft
`core` (head `9737657`), the head showed a green `core` while the ready run's shards were still
running. With the failing draft `core` (head `cc4a1de`, draft run 49088947923), the draft's red
`core` stayed the head's result after "Ready for review" while `scope`, `fast`, `docs`, and
`isolation-preflight` turned green, until the ready run's `core` succeeded about seven minutes
later (run 49089069433). How GitHub picks between check runs of one name is not documented
beyond this behavior, so the guarantee rests on that observation and on the draft `core` never
being green. The secret
scan deliberately stays on drafts: a secret pushed to a draft of this public repository is public
as well, and the scan takes under a minute. Pushes to `main`, manual runs, job names, and the
required-check set are unchanged. Dependabot opens its grouped pull requests monthly.

Amendment (2026-12-26, #58, lowest admitted dependencies): the matrix job `core-floors` installs
the built wheel on Python 3.12 with every direct runtime dependency at its declared floor and runs
the examples and the strict suite against that installation, in the same four shards, each on a VM
of its own that provisions and probes its runner like `core-tests`. `core` additionally needs all
four legs and accepts their skip only for a documentation-only change. The required-check set is
unchanged.
