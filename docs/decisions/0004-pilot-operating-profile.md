# ADR 0004: Pilot operating profile

Status: accepted, 2026-10-25; amended through 2026-12-03. Condensed for publication by
[ADR 0006](0006-public-release-as-iceshelf-capture.md): this version keeps the decisions and the
reasons the code depends on and leaves out the operator's host, network, and account details.

The first pilot embeds the core in SmartPaper NG (ADR 0003) on one operator's own hardware. The
operator parameters below size that pilot and explain the shape of the delivery paths. They are
targets for one deployment, not limits of the package. ADR 0002 requires the AppArmor worker
profile for production on AppArmor hosts.

## Decisions

1. **Device class.** The pilot uses a network scanner. Deliveries reach the spool intake
   (`ingest`/`watch`) through a producer; no scanner driver is part of the core. The tested
   device is a compact sheet-fed scanner with one-pass duplex and a 20-sheet ADF (Epson
   WorkForce ES-C380W).
2. **Volume and latency.** Pilot target: 50 to 200 pages per day in stacks of up to 50 sheets
   (updated 2026-11-01 from the initial "under 100 pages per day"). A delivered batch should be
   processed within about 5 minutes from deposit to a published result. These are targets for
   measurement, not measured capacity. The hard input limits apply: one PDF up to 128 MiB and
   1,000 pages, a batch of up to 32 inputs and 256 MiB in total.
3. **Production host.** Native work runs on an x86_64 host that can load the AppArmor worker
   profile and passes the in-container strict smoke run
   ([deployment isolation](../deployment-isolation.md)). Hosts without AppArmor stay
   development or pilot hosts. Externally hosted machines are not a target for documents.
4. **No external providers.** No external service receives documents or derived content: no
   cloud OCR, cloud SDK, hosted model, or hosted decision service. Local models are not
   affected. Any provider needs a new decision naming data classes, provider, region,
   retention, and budget. One such decision exists:
   [hosted models on synthetic data](#external-evaluation-of-hosted-models-on-synthetic-data-22-2026-11-04).
   In practice `local_only` is the operating mode.
5. **Output profiles.** Normal PDF is the output. A failed conversion is an error, never
   silently replaced. Narrowed on 2026-12-02:
   [Capture produces no PDF/A](#no-pdfa-output-19c-2026-12-02).
6. **Input scope.** The pilot accepts scanner output and digital PDFs, which made the
   [PDF support matrix](../pdf-support.md) a pilot prerequisite. Encrypted PDFs stay rejected.
   A changed derivative never claims that an original signature remains valid.

## Delivery paths

**The scanner never writes into the spool.** The device test (2026-10-25) showed that the
scanner writes over SMB directly under the final file name, keeps the file open for the whole
job, and on an aborted job closes the partial file before deleting it. The spool contract
treats a top-level regular file as a complete delivery, so a direct write could be secured
while still being written. Size and modification time are hints, never proof of completion.

**Promoter.** A staging area plus the device-agnostic promoter (`promote`) hands each closed
scan to the spool as a one-file batch with an `intake/1` manifest carrying the inspected
SHA-256. Quiet period 30 s. A file whose close was not observed (present at promoter start, or
after an event-queue overflow) is quarantined, never promoted; moving it back into staging is
the retry path. Further rules decided during the pilot:

- An occurrence that leaves staging and returns as an atomic rename after an overflow is
  accepted as completion evidence; identity and bytes are re-checked before the handover
  (2026-11-01).
- When startup recovery cannot prove where a promotion ended, the promoter stops fail-closed
  ("unresolved"), names the `promoting` receipt, and waits for an operator. Quarantine and
  continue was rejected to avoid a double ingestion (2026-11-01).
- Inspection timeouts and resource-limit failures quarantine the file with its isolation code;
  a configurable breaker (`--max-consecutive-failures`, default 3) stops the promoter only after
  the limit-hitting file is quarantined. Other isolation failures stop immediately (2026-11-01).

**WebDAV over HTTPS behind the promoter** became the pilot delivery path on 2026-10-26, after
SMB, FTPS, and e-mail were tested. The device buffers a job and uploads it only after scanning,
so an aborted scan sends nothing; the endpoint writes each upload under a hidden name and
renames it when complete. The endpoint requires TLS with a certificate the scanner validates
and an account of its own. The device's first upload is an empty placeholder under the final
name; the promoter's quiet period covers it.

**eSCL pull adapter** (`escl-pull`, `escl-queue`) is an explicit alternative path: a device
producer next to the promoter, outside the processing core. Core modules never import it, it
uses only the standard library, and it hands over only jobs with positive completion evidence.
Jobs are started manually by an operator from the host application, and the device's IP filter
should restrict eSCL to the host.

**Accepted residual risks** (2026-10-26): double-feed detection and a connection loss during
the upload were not measured and are not go-live conditions. An undetected double feed yields a
complete PDF with missing pages; after a connection loss, an empty or uninspectable placeholder
is quarantined, but the device's retry behaviour is unknown.

**Scan to e-mail** (2026-11-02, historical for SmartPaper NG): `mail-receive` is an SMTP
receiver on `aiosmtpd` in the optional extra `mail`; the core never imports it. It accepts a
session only from the device's address, after STARTTLS, with SMTP AUTH on a dedicated account
and exactly one configured recipient, limits a message to 30 MiB of decoded PDF, and refuses a
message without exactly one PDF attachment with a permanent error and a text-free receipt. On
2026-11-05 SmartPaper NG chose WebDAV and eSCL through its own scan worker instead; the
receiver stays available to other hosts.

**Host integration.** The intake store has an opt-in `--group-read` mode (directories 0750,
files 0640) so a host reads it through a reader group without write access. A stack is split by
separator sheets; a ready proposal may be released automatically by the host, a proposal with
review items waits for the operator. The scanned original stays held; only derived documents
are released. Joining batches of one stack fed in several ADF loads is the host's review step.

## AI document boundaries (2026-10-28)

The capture side has the model-independent contract `boundary-set/1`, `boundary-policy/1`, and
`proposal/2`. For the pilot policy, separator sheets cut, confident contradicting AI evidence
goes to review (`review_conflicts`), and AI splits always wait for the operator
(`release = review`) until a threshold is measured for the exact producer. Measurements use
local models on the synthetic corpus and report aggregate numbers only.

## External evaluation of hosted models on synthetic data (#22, 2026-11-04)

Hosted models may be evaluated only on the synthetic German capture suite (invented content,
manifest `synthetic: true`): no pilot corpus, no scanner output, no real document. Providers
(Mistral, Anthropic, OpenAI, Ollama Cloud) were reached through a gateway with a hard budget of
20 USD; region and retention were left at provider defaults because the data class holds no
personal or private content. The purpose was evaluation only: no producer was approved, and
production stays `local_only`. Decision 4 stays in force for everything else.

## No PDF/A output (#19c, 2026-12-02)

Capture produces **no PDF/A**. This narrows decision 5: normal PDF is the only output. Capture
has no PDF/A output profile, no PDF/A generation, and no PDF/A validator. A host or archive that
needs PDF/A converts and validates on its own side after Capture's output is published; Capture
makes no PDF/A or archival-compliance claim. Unchanged: a derived output removes a PDF/A claim
from document-level XMP and records the removal as `pdfa_claim`, because a modified derivative
cannot inherit the original's conformance claim
([PDF support matrix](../pdf-support.md#pdfa)).

Reason: no consumer has shown a need, and PDF/A would need both a generation path and a real
validator, the largest effort of the options. Not chosen: veraPDF now (a new Java runtime on the
host and in CI, plus a generation path), a commercial validator (license cost, a new vendor),
and leaving the question open. If a concrete need arises, the preferred direction is veraPDF as
the validator and a generation path built on pikepdf, not Ghostscript: Ghostscript is
AGPL-licensed and rewrites page content, which conflicts with page provenance.

## Storage ownership, acknowledgement, backup scope, and retention eligibility (#189, 2026-12-03)

The pilot operator accepted the recommended options D1 to D10 as far as each is decidable now
(for D5 the architectural target with a conservative operational start until the target
restore drill passes). This amendment changes no code, introduces no deletion policy,
scheduler, or cleanup, and keeps `storage-inventory` (`storage-inventory/1`) reporting
`eligible_files = 0` and `eligible_bytes = 0` for every class
([storage lifecycle](../storage-lifecycle.md)).

- **D1, ownership:** one accountable operator (role) owns the production host, host backups,
  quarantine resolution, and any remaining transition stack. On that host, SmartPaper NG owns
  its intake, run, database, and tenant-store volumes
  ([ADR 0003](0003-smartpaper-ng-integration.md)).
- **D2, acknowledgement and transfer evidence:** SmartPaper NG is the sole required consumer for
  the pilot. Responsibility transfers only upon a committed publication transaction
  (`apply:<plan_digest>` under lease fencing) that binds the full receipt chain, with no active
  job lease for that intake or run and a coordinated backup covering that state. Neither
  `completion/1` nor `completion/2` contains `source_sha256`; the chain therefore verifies (1)
  all source hashes of the accepted plan, (2) that plan's `plan_digest` against `COMPLETE`, and
  (3) `manifest_sha256` and the output hashes from `COMPLETE`, verified by `status`. Producer
  acknowledgement (`intake-ack/1`) proves intake durability only. Neutral consumers record the
  same plan-and-receipt-bound fields.
- **D3, backup scope:** back up at one consistent recovery point (1) the host database, tenant
  document store, accepted plans, and publication acknowledgements; (2) verified and resumable
  run directories; (3) intake originals with their `intake-record/1` and `intake-ack/1`, also
  for completed runs until a smaller retained set passes the restore drill
  ([recovery](../recovery.md#restore-from-a-backup)); and (4) quarantine and receipts. Exclude
  transient staging, locks, and in-flight `.tmp` files; the recognition cache is rebuildable.
- **D4, retention eligibility:** event-driven and bound to durable receipts and
  acknowledgements, never modification time alone. Pending spool entries, staging, unfinished
  temporary files, resumable or blocked runs, and locked workspaces are never eligible.
  Starting events per class are in the
  [storage lifecycle](../storage-lifecycle.md#decided-operating-rules-2026-12-03). Every class
  stays retained until numeric durations are set and the target restore drill passes.
- **D5, scanned originals:** the host's tenant store becomes the long-term archive for originals
  after verified import and coordinated backup, turning the intake store into a bounded buffer.
  Until the restore drill proves that, both copies are retained.
- **D6, quarantine and unresolved receipts:** manual resolution by the operator only; never
  eligible before an explicit disposition record and an audit window.
- **D7, recognition cache:** non-authoritative and rebuildable; default-retain
  (`regeneration_unverified`) until regeneration is confirmed; pruning is a separate task.
- **D8, mail receiver and transition stack:** `mail-receive` storage is outside the SmartPaper
  NG pilot; transition volumes stay frozen until the production handover completes.
- **D9, disk pressure:** a three-tier per-filesystem model on free bytes and free inodes
  (warning, admission stop fed into `readiness --min-free-bytes`, and a higher resume watermark
  with hysteresis), strictly separate from any deletion policy. Several roots on one filesystem
  are never summed.
- **D10, restore-drill gate:** no shortening of the retained set and no destructive cleanup
  until the exact proposed retained set passes a coordinated restore drill on a
  target-equivalent system ([recovery](../recovery.md#measured) times are mechanism timings,
  not recovery objectives).

Still open: volume paths on the target host, backup schedule and retention length, numeric
retention durations, the release timing of the intake buffer, audit windows, an optional
recognition-cache size cap, numeric disk thresholds, and the target host's recovery point and
recovery time objectives with their drills.
