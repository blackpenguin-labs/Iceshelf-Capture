# Storage ownership and retention

`iceshelf-capture storage-inventory` measures Capture storage on Linux. Every measured file is retained
(`eligible_files = 0`, `eligible_bytes = 0`). Capture records when it secures an original,
moves a delivery, or publishes a run. Only a consumer can attest to its own publication,
active leases, remaining jobs, and restore needs. The inventory accepts no host database or
document-store path.

On 2026-12-03, the owner recorded the decidable pilot rules for storage ownership,
receipt-bound transfer evidence, coordinated backup scope, event-driven eligibility starting
events, custody of scanned originals, quarantine disposition, recognition cache, mail/legacy
scope, the three-tier disk-pressure model, and the restore-drill gate in
[ADR 0004](decisions/0004-pilot-operating-profile.md#storage-ownership-acknowledgement-backup-scope-and-retention-eligibility-189-2026-12-03)
(#189). Numeric durations, thresholds, backup cadence, and recovery objectives remain open
until the operator selects them and the target restore drill passes; no deletion policy,
scheduler, or cleanup is introduced.

## Ownership and restore evidence

| Storage class (`storage-inventory/1` key) and decided owner | Creation, completion, and acknowledgement evidence | Coordinated backup and minimum restore dependencies | Eligibility rule and starting event |
| --- | --- | --- | --- |
| **Pending spool deliveries & adapter staging** (`spool_pending`; producer staging, eSCL downloads, and mail state are outside inventory totals) · Iceshelf (`scan` profile) for pilot spool; accountable pilot operator for host/transition adapters (D1, D8) | A producer renames a complete single file into the spool or publishes a batch with its final `intake/1` marker. A temporary name, an unfinished batch, or time since last write supplies no acknowledgement. | Keep original bytes, names, occurrence order, and the exact batch marker until durable intake and handover reconcile. Exclude transient staging and in-flight files from backups; reconcile before backup (D3). | **Permanently ineligible** for retention cleanup; owned by live delivery and ingester recovery (D4). Mail receiver storage (`iceshelf-capture mail-receive`) is out of Iceshelf pilot scope (#67, D8). |
| **Capture intake store** (`intake_staging`, `intake_originals`, `intake_records` — `STORE/staging`, `originals`, `intakes`) · Iceshelf (`scan` profile) volumes on the pilot host (D1) | Staged copies precede content-addressed originals. `intake-record/1` binds original hashes, occurrences, and batch marker; an original can serve several records. `intake-ack/1` records the producer-side move only; consumer transfer proof is external (D2). | Include originals, batch markers, `intake-record/1`, `intake-ack/1`, and any interrupted handover together in coordinated backups for active/unacknowledged intakes and for completed/acknowledged runs until a smaller retained set passes the #188 restore gate (D3, D5); exclude `intake_staging` (D3). | `intake_staging`: **permanently ineligible** (ingester recovery only). `intake_originals` and `intake_records`: starting event = receipt-bound consumer publication ack (D2) + zero active leases + verified coordinated backup (D4). Target custody: Iceshelf tenant store is authoritative; operationally retain both (`eligible_files = 0`) until #188 restore drill passes and #20 sets intake-buffer release timing (D5). |
| **Spool acknowledged deliveries** (`spool_acknowledged` — `SPOOL/acknowledged/<intake-id>`) · Iceshelf (`scan` profile) spool volume (D1) | The move follows durable intake; intake can crash between moving files and publishing `intake-ack/1`. `intake-ack/1` is producer-side only and never proves consumer publication (D2). | Keep the moved file or full batch with matching `intake-record/1` and store originals while consumer jobs may still read or reconcile them. Optional in backup once matching `STORE/originals` and `intake-record/1` are backed up (D3). | Starting event = durable `intake-ack/1` + verified store record and originals + confirmed host intake (D4). Numeric duration open under #20 (`eligible_files = 0`). |
| **Promoter / eSCL quarantine & handover receipts** (`quarantine`, `promotion_receipts` — `STATE/quarantine`, `STATE/receipts`) · Accountable pilot operator (D1, D6) | A move can precede its terminal `promote-receipt/1` or `/2` (or `mail-receipt/1` on non-Iceshelf hosts). An unresolved `promoting` receipt halts startup fail-closed (ADR 0004 #102). | Include `STATE/quarantine` and `STATE/receipts` in coordinated backups so unresolved incidents survive host failure, alongside any staging or acknowledged state needed for reconciliation (D3). | **Never auto-eligible** (explicit hold). Manual operator resolution only; starting event = explicit operator disposition record (retried or discarded) (D6). Post-disposition receipt audit window open under #20. |
| **Apply run directories** (`run_artifacts`, `run_receipts` — `RUN_DIR`: `.spcap/journal.jsonl`, `plan.json`, `features.json`, `manifest.json`, outputs, `COMPLETE`) · Iceshelf (`scan` profile) run volumes (D1) | Apply journals the accepted plan and outputs, then publishes `COMPLETE` (`completion/1` or `/2`) last. A complete run requires verification through `iceshelf-capture status` (`complete`) and receipt-bound hashes, plus external host publication ack (D2). | Include verified and resumable run directories in coordinated backups together with source originals, accepted plan, and host publication until any smaller retained set passes #188 (D3, D10). Interrupted runs also need the retained wheel and `pikepdf`/`qpdf` versions ([recovery](recovery.md#upgrade)). | Incomplete, `resumable`, `blocked` (`journal_missing`), or active-lock runs: **permanently ineligible** for retention cleanup (D4, D6). Completed runs: starting event = receipt-bound host publication ack (D2) + zero active leases + verified coordinated backup + post-publication recovery window and #188 restore drill of any smaller retained set (D4, D10). Numeric window open under #20. |
| **Recognition cache workspace** (`recognition_cache` — `WORKSPACE/.spcap/artifacts/index.jsonl`, blobs, `.blob-*`) · Iceshelf (`scan` profile) / recognition operator (D1, D7) | Under the workspace writer lock, Capture writes each observation blob before appending its key, digest, and size to `index.jsonl`. Entries are keyed by PDFium build since `0.1.0a21` (#195) and by the zxing-cpp version when the profile reads codes (#74). A damaged blob is reported and never overwritten; its page is recomputed on each run (#64). | Non-authoritative and rebuildable from originals, profile, and pinned engines/renderer; exclude from mandatory coordinated backups once confirmed regenerable (D3, D7). | Active writer lock or `.blob-*` temporaries: **permanently ineligible**. Cached blobs: starting event = no active writer lock + entry unreferenced or superseded by renderer upgrade (D4, D7). Retain by default (`regeneration_unverified`, `eligible_files = 0`); operator-triggered pruning deferred to a separate scoped task; optional size cap open under #20. |
| **Consumer / host publication state** (`host_publication` — always `external` in `storage-inventory/1`: jobs, leases, accepted plans, tenant blobs, DB rows, acknowledgements, backups) · Iceshelf (`scan` profile) for DB/tenant store; accountable pilot operator for host backups (D1, D2) | Host-owned transaction and lease: Iceshelf PostgreSQL job/lease/publication rows (`apply:<plan_digest>` under `job_still_owned` fencing) plus immutable tenant blobs; neutral consumer `<plan_digest>.json` acknowledgement (D2). | Primary subject of coordinated backup: restore host DB, tenant blobs, accepted plans, and acknowledgements at the same recovery point as Capture materials (D3, D10). | Governed by host retention policy; Capture reports `coverage: "external"`, `host_owned`, `host_lease_unverified`, and `eligible_files = 0`. |

## Decided operating rules (2026-12-03)

Recorded in
[ADR 0004](decisions/0004-pilot-operating-profile.md#storage-ownership-acknowledgement-backup-scope-and-retention-eligibility-189-2026-12-03)
(#189):

- **Accountable owners and scope (D1, D8):** One accountable pilot operator owns the
  production host, host backups, quarantine disposition, and the frozen volumes of the legacy
  intake stack until formal handover retires the rollback stack. Inside that host,
  Iceshelf (`scan` profile) owns its intake, run, PostgreSQL database, and tenant-store
  volumes. `iceshelf-capture mail-receive` storage is out of Iceshelf pilot scope (#67) while its contract stays
  documented for non-Iceshelf hosts.
- **Receipt-bound consumer transfer (D2):** Iceshelf is the sole required pilot consumer.
  Transfer is proven only when Iceshelf holds a committed publication transaction
  (`apply:<plan_digest>` under `job_still_owned` fencing) binding the full plan-and-receipt
  chain, zero active job leases remain for that intake/run, and a coordinated backup covers
  that state. Neither `completion/1` nor `completion/2` carries `source_sha256`; the verified
  chain checks all source hashes of the applicable source set (every input of the plan, via
  `check_plan` / `plan_source_hashes`) from the validated accepted plan, binds that plan's
  `plan_digest` to `COMPLETE`'s `plan_digest`, and matches `manifest_sha256` and output hashes
  (`output_sha256` in `completion/1`, `outputs` in `completion/2`) from `COMPLETE`, verified by
  `iceshelf-capture status`. `intake-ack/1` proves producer-side intake durability only. The evidence
  contract stays extensible for neutral or additional consumers (`<plan_digest>.json`).
- **Coordinated backup scope (D3):** Back up host DB, tenant store, accepted plans, publication
  acknowledgements, verified and resumable run directories, intake originals and records
  (`intake-record/1` / `intake-ack/1`) for both active/unacknowledged intakes and
  completed/acknowledged runs until a smaller retained set passes the #188 restore gate
  (aligning D3 with D5's conservative start and [recovery](recovery.md#restore-from-a-backup)),
  and `STATE/quarantine` + `STATE/receipts` at one consistent recovery point. Exclude transient
  staging, locks, and `.tmp` files; treat `recognition_cache` as rebuildable outside mandatory
  backups.
- **Event-driven eligibility and custody of scanned originals (D4, D5):** Eligibility is bound
  to durable receipts and acknowledgements, never `mtime` alone. Architecturally, the Iceshelf tenant
  store becomes the long-term authoritative archive for scanned originals after verified import
  and coordinated backup, making `STORE/originals` a bounded intake buffer (D5 target);
  operationally, both copies stay retained (`eligible_files = 0`) until the #188 target-host
  restore drill proves Iceshelf restores originals independently and #20 sets the release timing.
- **Quarantine and blocked runs (D6):** `STATE/quarantine`, unresolved `promoting` receipts
  (#102), and `blocked` / `journal_missing` runs (#196) require manual resolution by the
  accountable pilot operator and are never auto-eligible.
- **Recognition cache (D7):** Non-authoritative and rebuildable; default-retained in
  `storage-inventory/1` (`regeneration_unverified`, `eligible_files = 0`); any future
  operator-triggered pruning of unreferenced or superseded renderer-build entries requires a
  separate scoped task.
- **Three-tier disk-pressure model separated from deletion (D9):** Each target filesystem uses
  three levels on **both** free bytes and free inodes, strictly separated from any deletion
  policy:
  1. *Warning level* (report-only alert from `storage-inventory/1` capacity and host
     monitoring): alerts the accountable pilot operator; admission continues.
  2. *Admission-stop level* (fed into `iceshelf-capture readiness --min-free-bytes` / `check_readiness` →
     `readiness/1` `below_threshold` for free bytes, plus host-side inode check): pauses new
     intake/eSCL dispatch and job claims; lets in-flight writes and Apply steps finish or fail
     cleanly (`IO_ERROR` / `ENOSPC`) with evidence intact; never triggers automatic deletion.
  3. *Recovery / resume level* (higher free-byte and free-inode watermark above stop): prevents
     oscillation; admission resumes only after the operator reconciles jobs and restores
     capacity above the recovery watermark.
  Multiple roots on one filesystem are never summed.
- **Restore-drill gate (D10):** Target-host RPO and RTO must be recorded in #20. No shortening
  of the retained set and no destructive cleanup implementation is authorized until the exact
  proposed retained set passes the coordinated [restore drill](recovery.md#restore-from-a-backup)
  on a target-equivalent system (#188). Workstation drill times in
  [recovery](recovery.md#measured) are mechanism timings, not recovery objectives.

## Reading an inventory

Select explicit [CLI roots](cli.md#storage-inventory). The JSON reports the following.

- `files` and `bytes` count measured, singly linked regular files and their logical sizes.
  Directory blocks, lock files, allocation overhead, unknown names, foreign mounts and aliases
  contribute no bytes. The same inode contributes at most once across the invocation.
  Unmeasured content can occupy substantial space. The store, promotion state and recognition
  workspace are inspected only inside their documented class directories. Sibling directories,
  producer staging, eSCL downloads and mail state are outside the totals. The optional
  recognition store has its own selector even when it shares an Apply directory.
- Ages are whole seconds since each measured file's modification time at the start of the
  command. An empty class has null ages. Future timestamps contribute bytes and a gap, and
  have no age. Mtime establishes neither time since acknowledgement nor retention eligibility.
- Each class reports `observed`, `partial`, `unavailable`, `not_requested` or `external` coverage.
  A missing or unreadable directory produces a gap. Null counts mean no directory was
  observed. `partial` counts cover only the measured files. Observation-gap counts record
  encounters, and reasons can overlap. `blocked_files` equals measured files.
  `eligible_files` and `eligible_bytes` are always zero, including for host-owned content.
- `capacity` reports filesystem bytes and inodes available to the invoking user at each
  supplied root, identified by role and argument position. An unavailable value is null.
  Several roots may use the same filesystem. Adding these values would overstate capacity.
- Capture checks only directory metadata, validated intake and promotion controls, batch
  markers and the shape and named members of run receipts. It does not open PDFs, OCR
  blobs, plans or manifests to establish content identity. Use `iceshelf-capture status` to verify a
  selected run. A producer acknowledgement cannot authorize a consumer handoff.
- Readers use held descriptors and refuse symlink components, multi-linked files and nested
  mount points. Directories and controls are read with access-time updates disabled. On a
  writable filesystem with access times enabled, Linux requires ownership or `CAP_FOWNER`
  for these reads. A permission gap leaves other measurable classes available.
  Names, paths, digests, document data and exception text stay outside the report.
- The default budget covers 10,000 directory entries across all supplied roots. Metadata
  reads also have their format-specific limit and a shared 16 MiB budget. Reaching a limit
  makes coverage partial. Supply fewer roots or select a larger `--max-entries` to examine
  a larger inventory. Under concurrent changes the report can combine different moments.
  `active_writer` records a matching local writer visible in Linux's lock table. A host lease
  or a later writer can be invisible. The inventory takes no operational lock.

## Open operating choices

Ownership, transfer proof, backup scope, event-driven eligibility rules, custody authority,
quarantine disposition, cache classification, mail/legacy scope, the three-tier disk-pressure
model, and the restore-drill gate were decided on 2026-12-03 in
[ADR 0004](decisions/0004-pilot-operating-profile.md#storage-ownership-acknowledgement-backup-scope-and-retention-eligibility-189-2026-12-03).
The numeric values and target-host verifications below remain open; no speculative numbers
are recorded, and `iceshelf-capture storage-inventory` keeps reporting `eligible_files = 0` and
`eligible_bytes = 0`.

| Area | Still open | Dependency |
| --- | --- | --- |
| Physical volume map (D1) | Confirm the exact target-host mount and volume paths mapped to Iceshelf `scan` vs. operator custody. | Operator choices, target restore drill |
| Backup cadence and retention (D3) | Select backup schedule and backup retention length. | Operator choices |
| Numeric retention durations (D4) | Select per-class minimum retention durations and post-publication recovery window (or explicit indefinite retention). | Operator choices |
| Intake-buffer release timing (D5) | Set `STORE/originals` release timing after target restore drill proves Iceshelf tenant store and DB restore originals independently. | Operator choices, target restore drill |
| Post-disposition receipt audit window (D6) | Select optional audit retention duration for resolved quarantine and handover receipts. | Operator choices |
| Recognition cache size cap (D7) | Decide optional size cap for `recognize --store`. | Operator choices |
| Numeric disk-pressure thresholds (D9) | Select per-filesystem free-byte and free-inode warning, admission-stop, recovery/resume, and burst-reserve values after measuring the pilot workload and filesystem layout. | Operator choices |
| Recovery objectives and target restore drill (D10) | Record target-host RPO and RTO numbers and pass the coordinated restore drill on a target-equivalent system before any smaller retained set or cleanup policy. | Operator choices, target restore drill |

For the pilot acceptance, once the operator supplies the
numeric thresholds, exercise the agreed warning, admission-stop, and recovery levels on a
disposable target-equivalent system. At the stop point, demonstrate that new work pauses,
in-flight work preserves its evidence, zero files are deleted automatically, and the
accountable pilot operator can reconcile jobs and restore capacity above the recovery
watermark before resuming admission. The inventory supplies measurements only; threshold
configuration, an admission controller, and any destructive retention action require separate
decisions and validation.
