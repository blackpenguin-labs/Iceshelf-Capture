# Running strict isolation in containers

Strict isolation ([ADR 0002](decisions/0002-native-work-isolation.md)) runs every native PDF
worker inside a bubblewrap sandbox. It fails closed: when the sandbox cannot be built,
processing stops with `ISOLATION_UNAVAILABLE`. Containers need explicit settings for this,
because Docker's defaults block what bubblewrap needs. CI job `isolation-container` verifies
the settings below on Ubuntu with AppArmor for bubblewrap 0.9 (Ubuntu 24.04) and 0.12
(Debian 13), and that the defaults fail closed. It runs on every push and pull request on a
GitHub-hosted Ubuntu 24.04 runner. From 2026-10-31 until the move to GitHub-hosted runners on
2026-12-07 it ran only on request, because hosted runners did not start for the archive
repository (account billing); its steps passed by hand on an AppArmor host on 2026-10-31 for
both bases.

## Evidence (2026-10-21)

| Container options (Docker, Ubuntu host with AppArmor) | Result |
| --- | --- |
| Docker defaults | Fails closed: `No permissions to create new namespace` (seccomp) |
| Namespace seccomp profile + `systempaths=unconfined` | Fails: `Failed to make / slave` (AppArmor `docker-default` denies mount) |
| … + `apparmor=unconfined` | Fails: `loopback: Failed RTM_NEWADDR` (Ubuntu restricts user namespaces for unconfined processes) |
| … + `apparmor=iceshelf-capture-worker` | **Passes**, including a real strict `iceshelf-capture` inspect/plan/apply |

On a host without AppArmor (Arch/CachyOS), the seccomp profile plus `systempaths=unconfined`
is sufficient to run strict mode, but not for production (see
[residual risk](#trade-off-and-residual-risk)). A non-root container user works; root is not
required.

## Evidence (2026-10-25, issue #42)

The namespace calls were recorded with `strace -f` over the strict smoke run (preflight plus
13 worker sandboxes, bubblewrap 0.9.0 in the Ubuntu 24.04 image) and over the worker's
bubblewrap command on the host (bubblewrap 0.13.1). Both make the same calls:

| Call | Arguments | Granted |
| --- | --- | --- |
| `clone` | `CLONE_NEWNS\|NEWCGROUP\|NEWUTS\|NEWIPC\|NEWUSER\|NEWPID\|NEWNET` (+ exit signal) | only this namespace set |
| `unshare` | `CLONE_NEWUSER` (nested user namespace; the `--assert-userns-disabled` check expects `ENOSPC`) | only `CLONE_NEWUSER` |
| `clone` | no namespace flags (ordinary fork) | already by Docker's default |
| `mount`, `umount2`, `pivot_root` | sandbox construction | yes, unfiltered |
| `setns`, `clone3` | not called | no (`clone3` returns `ENOSYS`) |

`deploy/container/seccomp_probe.py` calls the remaining namespace operations from the
container's outer process, outside bubblewrap. Under the profile, `unshare(NEWUSER|NEWNS)`,
`clone(NEWUSER)`, and `setns` fail with `EPERM` and `clone3` with `ENOSYS`; with
`seccomp=unconfined` the kernel accepts or rejects the same calls on its own grounds, so the
denials come from seccomp. Against the previous profile, which allowed the seven calls
unconditionally, the probe fails. That profile's `clone3` grant never took effect: the
default's `ENOSYS` rule for `clone3` won over the appended allow rule.

## Evidence (2026-10-27, issues #70 and #64)

Run on the Ubuntu 26.04 host (Docker 29.9, `kernel.apparmor_restrict_unprivileged_userns=1`)
with the profile loaded under a test name, the
documented seccomp profile, and `systempaths=unconfined`. The GitHub-hosted job could not run
(hosted runners blocked by billing).

| Check | bubblewrap 0.9.0 (Ubuntu 24.04) | 0.11.1 (Ubuntu 26.04) | 0.12.0 (Debian 13) |
| --- | --- | --- | --- |
| Strict smoke under the previous profile | Passes | Passes | Fails: `bwrap: mounting proc: Permission denied` |
| Strict smoke (including OCR) under the new profile | Passes | Passes | Passes |
| `apparmor_probe.py confined` (23 cases) | Passes | Passes | Passes |
| `apparmor_probe.py control` (`apparmor=iceshelf-capture-control`) | Passes | Passes | Passes |
| `seccomp_probe.py narrow` and `kernel` | Pass | Pass | Pass |
| Docker defaults | Fail closed | Fail closed | Fail closed |

- **Cause of #70:** since 0.12 (bubblewrap commit "Mount /proc during setup"), bubblewrap
  binds `/oldroot/proc` onto `/proc` of its private setup root to resolve `O_PATH` fds.
  Complain mode recorded exactly this one extra mount (`srcname=/oldroot/proc/`, target
  `/proc/`, `rw, rbind`). The previous rule `deny mount /oldroot/proc/ -> **` blocked it, and
  explicit denials are not logged. The setup root is detached at bubblewrap's second
  `pivot_root`, so the bind never reaches the sandbox. The fd-based bind mounts resolve to
  real paths in AppArmor and need no new rule. 0.9.0 and 0.11.1 do not perform the bind
  (bubblewrap 0.10 was not tested).
- **Probe:** `deploy/container/apparmor_probe.py` reads Docker's masked paths from the outer
  process and from a fresh procfs inside bubblewrap, and tries to bind the outer `/proc`,
  `/proc/self`, `/sys`, and `/` into the sandbox. Under the profile all of these are denied; under
  the previous profile, 15 cases were allowed (`/proc/keys`, `/proc/interrupts`, `/proc/acpi`,
  and others). Under the control profile `apparmor-iceshelf-capture-control` (unconfined plus `userns`,
  which Ubuntu requires for bubblewrap), `/proc/keys` and the binds succeed, so these denials
  come from the profile. `/proc/kcore` and `/proc/timer_list` are already denied by
  the kernel to a non-root user (reported as `KERNEL`).
- **Capabilities:** enforce mode needs `sys_admin`, `net_admin`, and `sys_resource`; without
  any of them strict mode fails closed. Complain mode did not record `net_admin` or
  `sys_resource`, so the set was established by enforce runs. `setpcap` stays, because
  bubblewrap ignores `EPERM` when it drops the bounding set, so a denial would pass
  silently. `sys_ptrace` stays because complain mode recorded bubblewrap requesting it
  (`comm="bwrap" capname="sys_ptrace"`) and its effect on a denial is not established. The
  deployed containers
  (Iceshelf's scan worker and the pilot's `escl-pull` and `promote` services) run as non-root
  without effective capabilities, so the narrowed set binds only bubblewrap's user namespace.

## Required settings

1. **seccomp:** Docker's default profile plus only the calls bubblewrap makes (evidence
   above): `clone` with exactly bubblewrap's namespace set, `unshare(CLONE_NEWUSER)`, and
   `mount`, `umount2`, and `pivot_root`. `setns` stays denied and `clone3` keeps the default's
   `ENOSYS`, so glibc falls back to the filtered `clone`. Generate it with
   `python3 deploy/container/make_seccomp_profile.py seccomp-bwrap.json`. The script uses a
   pinned upstream version, checks its hash, and refuses a base without the `clone3` rule. No
   capabilities are added. If the worker's bubblewrap command or the bubblewrap version
   changes these calls, strict mode fails closed: the CI job catches this for the CI images
   (Ubuntu 24.04), and the in-container smoke run below for any other deployment image.
   Re-record them then.
2. **`systempaths=unconfined`:** Docker masks parts of `/proc`, which prevents bubblewrap from
   mounting the sandbox's private `/proc`. Inside the sandbox, the worker sees only its own
   PID namespace.
3. **AppArmor (required for production on Ubuntu and other AppArmor hosts):** load
   [`deploy/container/apparmor-iceshelf-capture-worker`](../deploy/container/apparmor-iceshelf-capture-worker)
   on the host (`sudo apparmor_parser -r deploy/container/apparmor-iceshelf-capture-worker`) and run the
   container with `apparmor=iceshelf-capture-worker`. It is `docker-default` plus `userns`, `pivot_root`,
   and only the mounts bubblewrap performs, as recorded in complain mode with the real worker:
   - its tmpfs base on `/tmp`;
   - rbinds from `/oldroot/**` into `/newroot/**` (never from `/proc` or `/sys`);
   - `proc` on `/newroot/proc`, `tmpfs` on `/newroot/dev`, and `devpts` on `/newroot/dev/pts`;
   - read-only remounts;
   - `/oldroot` rprivate and `/` as a slave;
   - with bubblewrap 0.12, the outer `/proc` onto `/proc` of bubblewrap's setup root only (it
     is detached before the sandbox starts).

   `pivot_root` is limited to bubblewrap's two pivots (into `/tmp` with the old root at
   `/tmp/oldroot`, and `/newroot` onto itself).

   It also permits writing exactly `/proc/sys/user/max_user_namespaces`, which bubblewrap's
   `--disable-userns` sets inside its own user namespace. It denies reads of the paths Docker
   masks by default (`/proc/kcore`, `/proc/keys`, `/proc/interrupts`, `/proc/timer_list`,
   `/proc/acpi`, `/sys/firmware`, and the others in Docker's list), because
   `systempaths=unconfined` lifts that masking. Capabilities are limited to `setpcap`,
   `sys_admin`, `sys_ptrace`, `net_admin`, and `sys_resource`, so run the container as a
   non-root user. Verified bubblewrap versions: 0.9.0, 0.11.1, and 0.12.0 (evidence above);
   re-record the rules for any other version.
   Do not use `apparmor=unconfined`: it
   does not work on Ubuntu, and it would remove the container profile entirely. A newer
   bubblewrap may need the rules re-recorded; the CI job fails if they no longer suffice.
   On an AppArmor host, production must not run the scan worker under `docker-default` or
   without a profile; check with `docker inspect --format '{{.AppArmorProfile}}' CONTAINER`
   that it reports `iceshelf-capture-worker`.
4. **Packages in the image:** `bubblewrap` and `libseccomp2` (see
   [`deploy/container/Dockerfile.preflight`](../deploy/container/Dockerfile.preflight)).

Docker CLI:

```bash
docker run --security-opt seccomp=seccomp-bwrap.json \
  --security-opt systempaths=unconfined --security-opt apparmor=iceshelf-capture-worker IMAGE
```

Compose:

```yaml
services:
  scan-worker:
    security_opt:
      - seccomp=./seccomp-bwrap.json
      - systempaths=unconfined
      - apparmor=iceshelf-capture-worker
```

Run `scripts/isolation-preflight.sh` and a strict `iceshelf-capture` run (see
[`deploy/container/strict-smoke.sh`](../deploy/container/strict-smoke.sh)) inside the deployed
container before enabling uploads; the CI job does the same with the real worker.
`--isolation limits-only` must not be used for untrusted input as a workaround.

## Trade-off and residual risk

These settings relax the container's outer boundary in exchange for the inner per-document
sandbox:

- any process in the container can create a user namespace with bubblewrap's namespace set
  (`clone`) and a nested user namespace (`unshare(CLONE_NEWUSER)`), and so reaches the
  kernel's user-namespace code, a recurring source of privilege-escalation bugs;
- `mount`, `umount2`, and `pivot_root` are allowed by seccomp, because their path arguments
  cannot be filtered;
- `/proc` is unmasked for Docker's purposes; on AppArmor hosts, `iceshelf-capture-worker` denies reads
  of the paths Docker masks by default again (#64), but not on hosts without AppArmor. The
  denies match these paths under any prefix, because repeated pivots or nested rbinds can
  place the outer `/proc` and `/sys` below another directory while a namespace is built.

This applies to the outer worker process too, which holds the database credentials. It never
parses documents: native parsing runs inside bubblewrap, whose own seccomp denylist blocks
mount and namespace calls again. Exploiting the grant first needs code execution in the outer
process.

On AppArmor hosts, `iceshelf-capture-worker` limits mounts to the recorded bubblewrap operations. On hosts
without AppArmor (or another LSM confining the container), nothing narrows mount targets
beyond the kernel's own rules: mounts then succeed only inside a mount namespace owned by the
new user namespace, so they do not change the container's view, but the kernel attack surface
above remains. Treat such hosts as development or pilot hosts, or confine the container with
an equivalent LSM profile before production.

Deployment on a specific host is part of the host application's integration
([ADR 0003](decisions/0003-smartpaper-ng-integration.md)) and its
[operating profile](decisions/0004-pilot-operating-profile.md). aarch64 is not yet verified.
