# Roadmap

Direction as of 2026-12-06. The project is an application-independent scanning and
document-processing core with a CLI. Iceshelf embeds it through a thin adapter, and other
applications use the same supported surface. [ADR 0001](decisions/0001-core-and-runtime.md) and
[ADR 0003](decisions/0003-smartpaper-ng-integration.md) establish that boundary. The host owns
authentication, tenant state, jobs and leases, and publication. The core owns bounded
processing, explicit page provenance, plans, artifacts, and verifiable completion.

Application independence does not promise every scanner protocol, every operating system, or
arbitrary PDF preservation. Broader support requires measured profiles. The deterministic
baseline needs no network, credentials, database, GPU, or model service. A document management
system or a generic standalone service is outside the delivery goal.

Live task acceptance and progress are in the repository's issues. This page describes direction
only; it is not a status board.

## Delivered baseline

| Area | What exists | Reference |
| --- | --- | --- |
| Plans and Apply | Inventory, versioned plans, reorder, exclusion, multi-input split and merge, explicit page provenance, `COMPLETE` receipts | [Architecture](architecture.md#versioned-contracts), [CLI guide](cli.md) |
| Runs | Run journal, resume, status, and verification of completed runs | [Recovery](recovery.md) |
| Recognition | Codes and separators, zones, OCR, the searchable derivative, orientation, and lossless deskew with a configurable fit floor | [CLI guide](cli.md#recognition-ocr-and-geometry) |
| Isolation | Native work in sandboxed child processes (bubblewrap, seccomp, AppArmor worker profile) | [ADR 0002](decisions/0002-native-work-isolation.md), [deployment isolation](deployment-isolation.md) |
| Intake | Spool intake, scanner promoter, eSCL pull adapter and request queue, optional e-mail receiver | [CLI guide](cli.md#spool-intake), [producer conformance](producer-conformance.md) |
| Embedding | Supported imports and commands, stable error codes, readiness checks, a neutral example host | [Consumer contract](consumer-contract.md) |
| PDF scope | Support matrix of kept, removed, and rejected features; no PDF/A output | [PDF support matrix](pdf-support.md) |
| Operation | Runtime compatibility matrix, storage inventory, rollout and rollback runbook | [Compatibility](compatibility.md), [storage lifecycle](storage-lifecycle.md), [rollout](rollout.md) |
| CI maintenance | Documentation scope skips backend jobs; `fast` checks documentation contracts, including license inventory drift; draft pull requests run only the secret scan and a failing `core` | [Contributing](../CONTRIBUTING.md#pull-requests-and-validation), [ADR 0002](decisions/0002-native-work-isolation.md) |

## Acceptance of the application-independent target

1. A documented supported API/CLI and a neutral consumer execute the complete installed-wheel
   flow outside the source tree, without application, web, database, or model imports.
2. Normal dependency resolution and the supported runtime matrix exercise native rendering and
   ink measurement as well as inventory and Apply under the documented isolation limits.
3. Every source occurrence, explicit copy or exclusion, output mapping, and completion receipt
   remains independently verifiable; supported, rejected, and unverified PDF properties are
   explicit.
4. A host uses a pinned, verified wheel and exposes feature and rejection information through
   its own adapter. The same core contracts work for the neutral consumer.
5. A deployment meets measured failure, restore, capacity, and storage-lifecycle criteria.
   Readiness distinguishes storage, worker and isolation, queue, policy, and publication.
6. Broader device or AI claims are backed by real-device and held-out data evidence. Optional
   AI and a second device are separate from the deterministic baseline.

Items 1 and 2 were accepted on 2026-12-02. Items 3 to 6 depend on the open work below.

## Open work

| Theme | Scope |
| --- | --- |
| Pilot acceptance | Crash, restore, and upgrade drills on a target-equivalent host; numeric retention durations and disk thresholds; real-device evidence for the scanner paths ([ADR 0004](decisions/0004-pilot-operating-profile.md)) |
| Optional automation on real scans | Calibrate the blank-page rule on real duplex backs; measure the release risk of AI boundary proposals on labeled batches. Both need data released for that purpose |
| PDF support | Verify the support matrix against further inputs ([PDF support matrix](pdf-support.md)) |
| Broader device support | Producer conformance beyond the simulator and a second scanner family |
| Later extensions | MCP as a thin adapter with durable job handles; bounded provider trials only under a new decision (ADR 0004, decision 4); local parsers evaluated against the baseline |
| Public project | A first release (tag, notes, and whether to upload to a package index), and a review before any container image is published ([ADR 0006](decisions/0006-public-release-as-iceshelf-capture.md)) |

Priorities are relative planning priorities, not incident severity; they are set on the issues.

## Boundaries

No external provider receives documents or derived content
([ADR 0004](decisions/0004-pilot-operating-profile.md)). Paper destruction or compliance
assertions do not follow from this software. This roadmap authorizes no deployment, package
publication, infrastructure, or destructive cleanup.
