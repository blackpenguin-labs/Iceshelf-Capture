# Producer conformance and eSCL profile matrix

Status: current for implemented behavior (`iceshelf-capture` 0.2.0a5); target behavior for
future multi-device support is marked separately in each section.

This reference separates **producer interoperability** (how scanners and delivery adapters hand
files to Capture) from **application independence** (how host applications embed Capture,
documented in the [consumer contract](consumer-contract.md)). Device-specific protocol handling
belongs to producers and adapters outside the processing core; a unit test enforces that no core
module imports `escl_*` or `models_escl` (`tests/test_escl_pull.py`).

> [!IMPORTANT]
> **Real-device boundary:** Hardware evidence covers only the pilot **Epson WorkForce ES-C380W**
> (firmware `08.13.GS05PC`, [ADR 0004](decisions/0004-pilot-operating-profile.md)). Testing a
> second scanner family (criterion 4 of #191) is **NOT_RUN** until
> the operator selects the device, firmware,
> permitted access, and advertised scan options. The Iceshelf adapter half of criterion 5 is
> also **NOT_RUN** here. Simulated coverage and real-device coverage are kept strictly separate
> below; Capture makes no universal scanner-compatibility claim.

## Producer paths in Capture

Capture supports three producer boundaries, all converging on the same spool (`intake/1`) and
intake store (`intake-record/1`, `intake-ack/1`):

| Path | Entry point | Producer class | Authority in code |
| --- | --- | --- | --- |
| Direct spool delivery | `iceshelf-capture ingest`, `iceshelf-capture watch` | Compliant producer using atomic rename or `intake/1` manifest-last | `intake_spool.py`, `intake_snapshot.py`, `intake_store.py`, `ingest.py` |
| Staging bridge (push) | `iceshelf-capture promote` | Direct-writing or placeholder-writing push scanner (WebDAV over HTTPS, SMB, or unused `iceshelf-capture mail-receive`) | `promote.py`, `promote_move.py`, `promote_state.py`, `models_promote.py` |
| eSCL pull adapter | `iceshelf-capture escl-pull`, `iceshelf-capture escl-queue` | Host-initiated HTTPS eSCL scanner pull (explicit alternative path) | `escl_protocol.py`, `escl_pull.py`, `escl_queue.py`, `escl_queue_models.py` |

## Producer contract

### File finality

**Implemented today:**

- **Direct spool (`iceshelf-capture ingest` / `iceshelf-capture watch`):**
  - *Single-file delivery:* The producer writes bytes under an in-progress name (leading `.`, or
    suffix `.part`, `.partial`, `.tmp`, `.crdownload`, `~`) and atomically renames to the final
    top-level name in the spool. In-progress names and `acknowledged` are ignored.
  - *Batch directory delivery:* The producer writes all payload files into a subdirectory and
    writes `intake.json` (`intake/1`) **last** (or prepares a hidden `.`-prefixed directory and
    atomically renames it into the spool). Intake checks the directory listing before and after
    copying: it must contain exactly `intake.json` plus the listed files (no extra non-in-progress
    entries). Optional `size_bytes` and `sha256` fields in `intake.json` are verified against the
    copied bytes (`blocked: manifest_mismatch`).
  - *Settling and snapshot verification:* `--min-age` (default 5 s) is only a settling hint for
    non-compliant producers, never proof of completeness. Intake copies every file while hashing
    and verifies `(dev, ino, size, mtime_ns, ctime_ns)` on both the held file descriptor and the
    path (`waiting: unstable` on any change).
- **Staging + promoter (`iceshelf-capture promote`, WebDAV/SMB push path):**
  - Scanners that write directly under the final name or upload a placeholder first (as the Epson
    ES-C380W does over WebDAV: 0-byte `PUT` placeholder, `LOCK`, real `PUT`, `UNLOCK`, backed by
    Apache `mod_dav_fs` `.davfs.tmp*` atomic renames) must write into a staging directory, never
    directly into the spool.
  - `iceshelf-capture promote` requires staging, spool, and state on one local filesystem and a live Linux
    `inotify` watch pinned through `/proc/self/fd`. A file is promoted only after an observed
    `CLOSE_WRITE` or `MOVED_TO`, a quiet period (default 30 s) without further writes, deletes,
    renames, or `ATTRIB` changes, an unchanged identity, a valid UTF-8 name other than
    `intake.json`, mtime not more than 1 s in the future, size between 1 byte and 128 MiB, a
    stable bounded read, and a passing isolated PDF inspection (`inventory_snapshot_result`).
  - Files present at promoter start or affected by `IN_Q_OVERFLOW` are quarantined as
    `unobserved_close`. After a quarantine move, an inode replaced during the move (a WebDAV real
    upload overwriting its placeholder) is rolled back into staging for a fresh quiet period; an
    in-place change stays quarantined as `unstable`.
  - Handover writes `<id>.promoting.json`, moves the file via `renameat2(RENAME_NOREPLACE)` into
    `SPOOL/.spcap-promote-<id>`, verifies inode and SHA-256, publishes `intake.json` (`intake/1`
    with `size_bytes` and `sha256`), renames to `SPOOL/scan-<id>`, and writes
    `<id>.promoted.json`.
- **eSCL pull (`iceshelf-capture escl-pull` / `iceshelf-capture escl-queue`):**
  - Finality comes from **positive protocol evidence**, not filesystem timing: `ScannerStatus`
    precheck (`Idle` and `ScannerAdfLoaded`), `POST /eSCL/ScanJobs` (`201 Created` with
    same-origin `Location`), `NextDocument` downloaded to `STATE/downloads/.download-<id>.pdf`
    (checking `Content-Length` truncation, `MAX_INPUT_BYTES` = 128 MiB, `MAX_JOB_BYTES` = 128 MiB,
    `fsync`, no-replace rename to `<id>.pdf`) until `404`, bounded wait for terminal `JobState`,
    and best-effort `DELETE` cleanup once a validated job URI exists (if `Location` is missing or
    unsafe, or a later transport/pin failure prevents `DELETE` from reaching the device, the
    scanner may retain the created job until an operator clears it).
  - The acceptance gate (`escl_pull.accept`) promotes only if `JobState == "Completed"`, every
    observed `AdfState` is in `{ScannerAdfLoaded, ScannerAdfEmpty, ScannerAdfProcessing}`,
    exactly one document arrived, isolated PDF inspection passes, and
    `inventory.source.page_count == ImagesCompleted`. Otherwise downloaded files are quarantined
    under `STATE/quarantine/` with a `promote-receipt/2` receipt, or reported as `no_document`
    when zero documents arrived. Handover to the spool uses the same `Handover.promote` as
    `iceshelf-capture promote`.
  - In `iceshelf-capture escl-queue`, `RESULTS/<request_id>.json` (`escl-result/1`) is the commit point.
    Before scanning, `STATE/queue-running/<request_id>.json` is written and fsynced; on crash
    recovery, a marker without a result publishes `outcome: "failed", code: "interrupted"` and
    never re-runs the scanner.

**Target behavior (not yet implemented):**

- Multi-device eSCL profiles may need device-specific finality checks (for example `JobStateReasons`
  or explicit `ScannerCapabilities` checks) once a second device family is selected in #20.
- Hardware double-feed detection remains unverified on real devices (accepted residual risk in
  [ADR 0004](decisions/0004-pilot-operating-profile.md)); Capture fails closed on reported ADF
  faults (`ScannerAdfMultipickDetected`, etc.) but cannot detect an unreported double feed.

### Ordering

**Implemented today:**

- **Within a PDF:** Page order is the PDF's own sequence as delivered by the producer. For duplex
  ADF scans in the tested profile, pages arrive in sheet reading order (sheet 1 front, sheet 1
  back, sheet 2 front, sheet 2 back, ...) with upright back sides. Blank back pages are retained
  intact by `escl-pull`, `promote`, and `ingest`; Capture never silently drops blank pages at
  intake (blank exclusion is an explicit downstream planning/review step with page accounting).
- **Within a multi-file `intake/1` batch:** File order is explicitly defined by the `files` array
  in `intake.json` and persisted as 1-based `position` (`1..N`) in `intake-record/1`. Neither
  `iceshelf-capture promote` nor `iceshelf-capture escl-pull` emits multi-file batches today (both emit 1-file
  `scan-<id>/` batches).
- **Across deliveries:** `classify_spool` and `iceshelf-capture promote` sort directory entries by raw byte
  order (`os.fsencode`) for deterministic reporting, not by capture timestamp. `iceshelf-capture escl-queue`
  executes valid pending requests ordered by `(created_at, filename)`, one at a time.
  `list_intakes` returns records sorted lexically by `intake_id`
  (`in-<YYYYMMDDTHHMMSSZ>-<16 hex>`): one-second UTC wall-clock precision followed by a random
  hex suffix, with no chronological or delivery-order guarantee (deliveries secured within the
  same second are ordered by their random suffix, and wall-clock adjustments can invert
  timestamps; a host that needs delivery order must record its own sequence).
- **Stacks larger than feeder capacity:** A physical stack split across multiple ADF loads arrives
  as separate jobs and separate spool batches. Joining batches belongs to the host application.

**Target behavior (not yet implemented):**

- Any future producer profile that delivers one file per page must supply an explicit,
  deterministic page order (for example via an ordered `intake/1` manifest or ordered page
  assembly) and must never rely on unsorted directory listings or filesystem mtime ties.
- If a future duplex scanner returns 180°-rotated back sides, normalization belongs either to an
  explicit device profile or to downstream orientation planning, never to silent re-ordering.

### Duplicate identity

**Implemented today:**

- **Content-addressed originals:** `IntakeStore` stores original bytes at
  `STORE/originals/<sha256>` using exclusive hard links (`intake_store.py`). If `originals/<sha256>`
  already exists, Capture re-hashes the stored file to confirm byte equality and refuses on
  corruption; originals are never overwritten.
- **Crash-retry idempotency at intake:** `ingest.py` reuses an *unacknowledged* `intake-record/1`
  when `(kind, spool_name, marker_sha256)` and ordered `[(name, sha256)]` match. Once an intake is
  acknowledged, a second spool delivery carrying identical PDF bytes creates a **new** `intake_id`
  pointing to the same `originals/<sha256>` (with its own `intake.json` manifest original when
  `staging_name` differs).
- **No cross-job content deduplication in `promote` or `escl-pull`:** Every promoted scan receives
  a fresh `pr-<timestamp>-<hex>` ID and `scan-<id>/` batch. Two consecutive scans with identical
  bytes produce two distinct spool batches and two distinct intake records sharing one stored
  original blob. Within a single eSCL job, serving the same (or a second) document twice is
  rejected and quarantined as `document_count`.
- **Request-level idempotency in `escl-queue`:** `RESULTS/<request_id>.json` deduplicates by
  lowercase canonical UUID `request_id`. Re-submitting the same `request_id` after a result exists
  never re-scans; the duplicate request is archived in `REQUESTS/done/` with a unique suffix if
  needed, and the existing result is preserved unchanged.
- **Unused `mail-receive`:** Deduplicates SMTP resends by SHA-256 in its state directory to handle
  lost `250` responses.
- **Host responsibility:** Deciding whether two acknowledged intakes with the same `sha256` are an
  accidental duplicate or an intentional rescan belongs to the host consumer (for example
  `examples/neutral_consumer.py` deduplicates publication by `plan_digest` and `output.sha256`;
  Iceshelf deduplicates imports by SHA-256).

**Target behavior (not yet implemented):**

- Cross-job duplicate suppression on scanner channels is intentionally not planned inside Capture
  core or `escl-pull`; Capture's contract is to preserve exact original SHA-256 identity so hosts
  can enforce their own duplicate policy.

### One-document versus per-page delivery

**Implemented today:**

- **`iceshelf-capture escl-pull` / `iceshelf-capture escl-queue`:** Strictly **one PDF document per job**
  (`len(names) == 1`). If a device serves 2 or more documents via `NextDocument`, `escl-pull`
  downloads at most `MAX_JOB_DOCUMENTS = 2` (within `MAX_JOB_BYTES = 128 MiB`), refuses to store
  further bodies, sends `DELETE`, and quarantines the downloaded files with `reason="document_count"`
  (exit 2). Nothing reaches the spool.
- **`iceshelf-capture promote`:** One regular PDF file per staging entry becomes one 1-file `scan-<id>/` batch
  in the spool. It never stitches per-page files into a multi-page PDF.
- **`iceshelf-capture ingest` / `iceshelf-capture watch`:** Supports both single-file deliveries and ordered multi-file
  `intake/1` batch directories (up to `MAX_BATCH_FILES = 32` files, `128 MiB` per file, `1 GiB`
  per batch), without parsing or merging them.

**Target behavior (not yet implemented):**

- Supporting a scanner family that returns one PDF or image per page over eSCL `NextDocument`
  requires an explicit, opt-in multi-document device profile specifying document limits, page
  ordering, cross-document `ImagesCompleted` accounting, and either multi-file `intake/1` handover
  or explicit PDF assembly outside parser-free intake. Until such a profile exists, per-page eSCL
  delivery remains rejected fail-closed (`document_count`).

### Supported formats

**Implemented today:**

| Stage | Accepted formats | Limits | Behavior for unsupported formats |
| --- | --- | --- | --- |
| Spool intake (`iceshelf-capture ingest`, `iceshelf-capture watch`) | Any regular file (parser-free); magic-byte `media_type` sniffed for `application/pdf`, `image/tiff`, `image/jpeg`, `image/png`, fallback `application/octet-stream` | 128 MiB/file, 32 files/batch, 1 GiB/batch, 1 MiB `intake.json` | Secured as `application/octet-stream` (not rejected at intake) |
| Scanner promoter (`iceshelf-capture promote`) | Valid, unencrypted PDF passing isolated `inventory_snapshot_result` | 1 byte–128 MiB, `<= 1,000` pages | Quarantined as `inspect_failed` (or `empty` / `too_large`); never promoted |
| eSCL adapter (`iceshelf-capture escl-pull`, `iceshelf-capture escl-queue`) | Requests `application/pdf` only (`pwg:DocumentFormat` and `scan:DocumentFormatExt`); body validated by isolated PDF inspection | 128 MiB/doc, `MAX_JOB_BYTES = 128 MiB`, 1 doc/job, `<= 1,000` pages | Non-PDF bytes (e.g., `image/jpeg`) quarantined as `inspect_failed` (`error="INPUT_REJECTED"`, exit 2); device HTTP rejection on create -> `failed`/`transport_error` (exit 4) |
| Processing core (`plan`, `apply`) | Unencrypted PDF within [PDF support matrix](pdf-support.md); normal PDF output only (no PDF/A, [ADR 0004](decisions/0004-pilot-operating-profile.md#no-pdfa-output-19c-2026-12-02)) | 128 MiB/input, 1,000 pages/input, 32 inputs, 256 MiB total | Rejected with structured error code (`INPUT_REJECTED`, etc.) |

**Target behavior (not yet implemented):**

- Image-only scanner outputs (`image/jpeg`, `image/png`, `image/tiff`) are not accepted by
  `iceshelf-capture promote`, `iceshelf-capture escl-pull`, or the PDF processing core today. If #20 selects a scanner
  family that cannot emit `application/pdf`, image wrapping or image-producer support will require
  its own explicit design and contract.

### Handoff and acknowledgement responsibility

No partial or failed scan may be acknowledged as durable intake or published to a host as success.
Each stage owns one explicit durable boundary:

| Boundary | Writer | Durable commit point | On failure / interruption | What is NOT implied |
| --- | --- | --- | --- | --- |
| Scanner -> Staging (WebDAV/SMB) | Scanner / HTTP server | Completed file in `STAGING` | Partial upload hidden by server (`.davfs.tmp*`) or caught by promoter | Not yet inspected, promoted, or durably ingested |
| Staging / eSCL -> Spool | `iceshelf-capture promote` or `iceshelf-capture escl-pull` | Atomic `renameat2(RENAME_NOREPLACE)` of `.spcap-promote-<id>` to `SPOOL/scan-<id>/` (with `intake.json` carrying `sha256`), then `STATE/receipts/<id>.promoted.json` | Quarantined in `STATE/quarantine/` with `<id>.quarantined.json` (a receipt with `stayed_in_staging` and no location leaves the entry in staging, for example a non-regular entry, which the promoter's next round blocks), or discarded mid-stream (`too_large`, truncated `Content-Length`, `no_document`); startup recovery settles unfinished `<id>.promoting.json` fail-closed | Spool presence is not durable intake or host publication |
| Spool -> Intake store | `iceshelf-capture ingest` / `iceshelf-capture watch` | `STORE/originals/<sha256>` + `STORE/intakes/<id>.json` (`intake-record/1`), fsynced | Delivery stays `waiting` or `blocked` in spool; nothing moved or acknowledged | Durable intake does not imply host processing |
| Intake store -> Spool ack | `iceshelf-capture ingest` / `iceshelf-capture watch` | Source moved to `SPOOL/acknowledged/<id>/`, then `STORE/intakes/<id>.ack.json` (`intake-ack/1`) | Conflict keeps source untouched and reports `blocked: ack_conflict`; crash after move finishes ack on next round | Acknowledgement of spool pickup does not imply host publication |
| eSCL request -> Result | `iceshelf-capture escl-queue` | `RESULTS/<request_id>.json` (`escl-result/1`, mode `0640`), then request moved to `REQUESTS/done/` | Crash after `queue-running` marker publishes `failed`/`interrupted` and never re-scans | `outcome="promoted"` means handed to spool, not yet ingested or published by the host |
| Intake store -> Host output | Host application (e.g., [neutral consumer](../examples/neutral_consumer.py), Iceshelf) | Capture `COMPLETE` receipt verified -> host stores outputs -> host writes its own acknowledgement | Host stops/resumes without publishing unverified outputs ([recovery](recovery.md)) | Capture owns neither host leases nor host publication |

---

## eSCL capability and profile matrix

> [!NOTE]
> **Fixed profile, not universal capability negotiation:** `iceshelf-capture escl-pull` and `iceshelf-capture escl-queue`
> do **not** call `GET /eSCL/ScannerCapabilities`. The profile below was developed around the
> **Epson WorkForce ES-C380W** (firmware `08.13.GS05PC`, eSCL 2.9 over HTTPS, Mopria Scan 1.4,
> ADF-only), and device allowlists in `escl-devices/1` and `escl-devices/2` are
> operator-configured rather than negotiated. The table separates options **verified on the Epson
> device** from options that are **implemented and simulator-covered only** (unverified on real
> hardware).

| Dimension | Implemented Capture profile | Epson ES-C380W device status | Wire representation (`ScanSettings` / HTTP) | Unsupported option or mismatch behavior | Target (multi-device, not implemented) |
| --- | --- | --- | --- | --- | --- |
| **Input source** | Fixed **ADF / Feeder** only; flatbed (`Platen`) not supported | **Tested on device** (`Feeder`, ADF-only hardware) | `<pwg:InputSource>Feeder</pwg:InputSource>`; `ScannerStatus` requires `<scan:AdfState>` | No CLI or queue option for flatbed. A platen-only device omitting `<scan:AdfState>` fails `parse_status` -> `failed`/`transport_error` (`Invalid ScannerStatus XML.`, exit 4) | Explicit source selection (`Feeder` vs `Platen`) and capability-aware status parsing if #20 requires flatbed |
| **Duplex** | Simplex (`false`, default) or Duplex (`true`); gated by `allowed.duplex` in `escl-queue` | **Tested on device** (simplex E1 and duplex E2 / Iceshelf runs; upright back sides) | `<scan:Duplex>false</scan:Duplex>` or `true` | Disallowed in `escl-queue` -> `request_invalid` (no device contact). Device HTTP rejection (`400`/`409`/`415`/`501`) -> `failed`/`transport_error` (exit 4). Assumes upright back sides (180° back-side flip quirk not handled in adapter) | Capability-validated duplex and per-profile back-side rotation metadata if needed by #20 |
| **Colour mode** | `grayscale` (default), `rgb`, `bw`; gated by `allowed.colors` in `escl-queue` | **`grayscale` (`Grayscale8`) tested on device**; `rgb` (`RGB24`) and `bw` (`BlackAndWhite1`) implemented and simulator-covered only (unverified on device) | `<scan:ColorMode>` mapped to `Grayscale8`, `RGB24`, `BlackAndWhite1` | Any other value -> `configuration_error` (exit 4) before device contact, or `request_invalid` in `escl-queue`. Device HTTP rejection -> `failed`/`transport_error` (exit 4) | Negotiate or map device-supported color modes per device profile |
| **Resolution** | Symmetric `100`, `200`, `300` (default), `600` dpi; gated by `allowed.resolutions` in `escl-queue` | **`300` dpi tested on device**; `100`, `200`, `600` dpi implemented and simulator-covered only (unverified on device) | `<scan:XResolution>N</scan:XResolution>` and identical `<scan:YResolution>N</scan:YResolution>` | Any other integer/value (e.g., `75`, `150`, `1200`) or asymmetric X/Y -> `configuration_error` (exit 4) before device contact, or `request_invalid` in `escl-queue`. Device HTTP rejection -> `failed`/`transport_error` | Support device-advertised discrete resolutions (e.g., 150 dpi) per profile |
| **Scan region and length** | Always sends one explicit region in 1/300 in (resolution-independent), default **A4** (`2480 × 3508`, offset `0,0`); configurable via `--region a4\|WIDTHxHEIGHT[+X+Y]` or `escl-devices/2` `region`. Bounds: width/height `> 0`, offsets `>= 0`, `x + width <= 3600` (12 in), `y + height <= 36000` (120 in). Automatic length detection **not implemented** | **Implemented and simulator-covered only** (explicit `pwg:ScanRegion` for A4 and configurable long regions is unverified on device after #131; earlier Epson runs sent no `ScanRegions`) | `<pwg:ScanRegions><pwg:ScanRegion>` with `<pwg:ContentRegionUnits>escl:ThreeHundredthsOfInches</pwg:ContentRegionUnits>`, `XOffset`, `YOffset`, `Width`, `Height`; fixed prefixes `scan`, `pwg`, `escl` | Out-of-bounds, non-integer, unknown preset (e.g., `letter`), or `region` in `escl-devices/1` -> `configuration_error` (exit 4) / `Invalid device config` before device contact. Mixed/long pages returned within profile are preserved | Capability-checked min/max width/height clamping or per-request region (`escl-request/2`) if needed |
| **Media type / format** | Fixed **PDF only**, single document per job (`<= 128 MiB`, `<= 1,000` pages) | **Tested on device** (`application/pdf`, 1 multi-page PDF/job); non-PDF, multi-document, and oversized rejection simulator-covered only | `<pwg:DocumentFormat>application/pdf</pwg:DocumentFormat>` and `<scan:DocumentFormatExt>application/pdf</scan:DocumentFormatExt>` | No option for JPEG/PNG/TIFF/PDF-A. Device rejecting PDF on create -> `failed`/`transport_error` (exit 4). Device serving non-PDF bytes (e.g., `image/jpeg`) on `NextDocument` -> `quarantined`/`inspect_failed` (`INPUT_REJECTED`, exit 2). `> 1` document -> `quarantined`/`document_count` (exit 2). Exceeding `MAX_INPUT_BYTES`/`MAX_JOB_BYTES` -> discarded, `quarantined`/`too_large` (exit 2) | Explicit multi-document or image-wrapping profile only if #20 selects a device without multi-page PDF |
| **Transport & pinning** | HTTPS only, TLS >= 1.2, SHA-256 DER pin checked on every connection before any HTTP bytes (no CA/hostname verify, no TOFU); `Host` header includes port; eSCL has no protocol auth (host access restricted by LAN/IP filter) | **Tested on device** (TLS 1.2, pinned self-signed cert, `Host` with port); pin mismatch, mid-job cert swap, and unreachable host simulator-covered only | `HTTPSConnection` per request, `Host: <host>:<port>`, `Content-Type: text/xml; charset=utf-8` | Plain `http://` or malformed pin -> `configuration_error` (exit 4). Pin mismatch (initial or mid-job) -> `failed`/`transport_error` (`Device certificate pin mismatch.`, exit 4, zero HTTP bytes sent on untrusted cert). Unreachable host -> `failed`/`transport_error` (exit 4) | Optional CA-verified or authenticated transport profile if a future device family supports it |
| **Precheck & status XML** | `GET /eSCL/ScannerStatus` requires `pwg:State == "Idle"` and `scan:AdfState == "ScannerAdfLoaded"`; XML `<= 1 MiB`, UTF-8, no NUL/`DOCTYPE`/`ENTITY`; requires `ImagesCompleted` integer on every `JobInfo`; `JobStateReasons` not parsed | **Tested on device** (`Idle`, `Processing`, `ScannerAdfLoaded`, `ScannerAdfEmpty`, `ScannerAdfProcessing`, `ImagesCompleted`); ADF faults (E4/E5), standby (`Down`/`Stopped`/waking `503`), malformed/oversized XML, and duplicate `JobInfo` simulator-covered only | `GET /eSCL/ScannerStatus` before create and polled every `--poll-interval` (default 1 s) | Busy (`Processing`), standby/stopped (`Down`, `Stopped`, `Testing`), empty (`ScannerAdfEmpty`), or ADF fault at precheck -> `refused`/`precheck` (exit 3, no POST). Malformed/oversized XML or duplicate `JobInfo` for active job -> `failed`/`transport_error` (exit 4) | Parse `JobStateReasons` for richer diagnostics; tolerate unrelated historical `JobInfo` entries with non-matching URI formats if needed |
| **Job URI & lifecycle** | `POST /eSCL/ScanJobs` expects `201 Created` + same-origin `Location` matching `^/eSCL/ScanJobs/[A-Za-z0-9._~-]+/?$` (no `.`, `..`, `%`, query, fragment); `GET <job>/NextDocument` until `404`; bounded wait (`--timeout`) for terminal `JobState in {Completed, Canceled, Aborted}`; attempts `DELETE <job>` once a validated job URI exists (accepts `200`, `202`, `204`, `404`) | **Tested on device** (`201` + `Location`, blocking `NextDocument` 200/404, `Completed`/`Canceled`/`Aborted`, `DELETE` `404`); `503` retries, `DELETE` `200`/`202`/`204`/`500`, partial transfers, and signal stops simulator-covered only | `POST /eSCL/ScanJobs`, `GET <job>/NextDocument`, `DELETE <job>`; `503` retried up to `--max-attempts` (default 4, `Retry-After` capped at 2 s); `--timeout` 10 s, `--document-timeout` 300 s | Missing/foreign/traversal `Location` (or `JobUri` containing unsupported characters such as `:` in `urn:uuid:...`) -> `failed`/`transport_error` (exit 4); `DELETE` is **not** sent without a validated URI, so a created job may stay on the device for operator cleanup; the report then says `The scan job may remain on the device.` Transport errors, timeouts, or mid-job pin mismatches can likewise prevent `DELETE` from reaching the device. Non-`Completed` job with document -> `quarantined`/`job_not_completed` (exit 2). Any ADF state outside `ADF_SAFE` -> `quarantined`/`adf_fault` (exit 2). `page_count != ImagesCompleted` -> `quarantined`/`image_count_mismatch` (exit 2). No document -> `no_document` (exit 3). `DELETE` returning non-{200,202,204,404} -> `failed`/`transport_error` (quarantines downloaded file). `SIGINT`/`SIGTERM` -> immediate `DELETE` bounded by `--timeout`, `failed`/`transport_error` (exit 4) | Confirm `Location`/`JobUri` syntax (e.g., `urn:uuid:...`) and job-release semantics against #20's second device family |

---

## Conformance verification

### Reusable simulator suite (simulated coverage)

The local HTTPS eSCL simulator (`tests/escl_sim.py`, `tests/escl_sim_scenarios.py`,
`tests/escl_sim_types.py`, `tests/escl_sim_xml.py`, `tests/escl_queue_helpers.py`) replays
deterministic device profiles and fault timelines using synthetic TLS material and synthetic PDFs
only. Every case asserts that no partial or failed scan reaches the spool or is acknowledged as
success, and positive end-to-end cases verify original SHA-256 integrity, independent PDFium page
content/order/geometry, and page occurrence accounting through
[examples/neutral_consumer.py](../examples/neutral_consumer.py) (#186).

| #191 test plan area | Previously covered | Added in #191 part 1 | Documented outcome / guarantee |
| --- | --- | --- | --- |
| Multi-sheet duplex order | `e2_duplex_stack` in `tests/test_escl_pull.py` (26 blank pages, count + hash) | `duplex_ordered_stack` in `tests/test_escl_conformance.py`: 3 sheets (6 labeled sides `S1-F`..`S3-B`) through `escl_pull` -> `ingest_once` -> `neutral_consumer.run` | `promoted` (exit 0); exact PDFium side order & 0° rotation; original SHA-256 preserved across all hops; 6 source pages explicitly accounted for |
| Blank backs | None | `tests/test_escl_conformance.py`: (1) 3 duplex sheets with blank backs on sheets 1 & 2 retained end-to-end; (2) dropped blank back with mismatched `ImagesCompleted` | (1) `promoted` (exit 0), all 6 pages kept and accounted for; (2) `quarantined` (`image_count_mismatch`, exit 2), spool empty |
| Mixed / long pages within profile | `tests/test_escl_scan_region.py`, `tests/test_escl_scan_region_sim.py` (A4 default, 600 dpi, `2480x7016` long sheet, invalid regions) | `mixed_and_long_pages_stack` in `tests/test_escl_conformance.py`: mixed A4 + A5 + 2×A4 long page with `ScanRegion(2480, 7016)` through `escl_pull` -> `ingest_once` -> `neutral_consumer.run` | `promoted` (exit 0); per-page MediaBox sizes, order, hash, and occurrence accounting preserved |
| Unsupported format / option | `tests/test_escl_queue.py` (disallowed/unknown options), `tests/test_escl_scan_region*.py` (invalid regions), `tests/test_escl_pull.py` (`b"not a PDF"`) | `tests/test_escl_conformance_failures.py`: (1) invalid local resolution/color/pin/HTTP URL; (2) device rejects `POST /eSCL/ScanJobs` with `400`/`409`/`415`/`501`; (3) device serves real JPEG (`image/jpeg`) on `NextDocument` | (1) `failed`/`configuration_error` (exit 4, zero requests); (2) `failed`/`transport_error` (exit 4, no spool/quarantine); (3) `quarantined`/`inspect_failed` (`INPUT_REJECTED`, exit 2), `DELETE` sent, spool empty |
| Empty ADF | `tests/test_escl_pull.py` (`e6_empty_adf` precheck `refused` + post-precheck race `no_document`/`Aborted`), `tests/test_escl_queue.py` (`refused`) | Reused existing coverage | Precheck: `refused`/`precheck` (exit 3, no POST); race: `no_document` (`Aborted`, exit 3, `DELETE` sent), spool empty |
| Busy / standby / unreachable device | `tests/test_escl_pull.py` (`Processing` precheck `refused`, `503` on `NextDocument` retried/exhausted) | `tests/test_escl_conformance_failures.py`: (1) `Down`/`Stopped`/`Testing` precheck; (2) standby `503` on `ScannerStatus` waking vs exhausted; (3) `503` exhausted on `POST /eSCL/ScanJobs`; (4) unreachable loopback port in both `escl_pull` and `escl_queue` | Precheck states: `refused`/`precheck` (exit 3); waking `503` recovers (`promoted`), exhausted/busy create/unreachable: `failed`/`transport_error` (exit 4), spool empty |
| Cancellation | `tests/test_escl_pull.py` (`e3_panel_cancel` with 0 docs -> `no_document`), `tests/test_escl_recovery.py` (`SIGINT`/`SIGTERM` mid-`NextDocument`) | `panel_cancel_with_partial_document` in `tests/test_escl_conformance_failures.py`: valid 2-page PDF delivered before `JobState=Canceled` | `quarantined`/`job_not_completed` (exit 2), `DELETE` sent, spool empty (never promoted) |
| Partial transfer | None | `partial_transfer` in `tests/test_escl_conformance_failures.py`: (1) truncated `Content-Length`; (2) broken `Transfer-Encoding: chunked`; (3) close-delimited truncated PDF | (1–2) `failed`/`transport_error`, partial `.download-` removed, `DELETE` sent, spool/downloads empty; (3) `quarantined`/`inspect_failed` (`INPUT_REJECTED`), `DELETE` sent, spool empty |
| Duplicate delivery | `tests/test_escl_pull.py` (`two_documents_in_job`, third doc cap), `tests/test_escl_queue.py` (duplicate `request_id` idempotency) | `tests/test_escl_conformance.py` + `tests/test_escl_conformance_failures.py`: (1) identical PDF twice in one job; (2) identical PDF across two consecutive jobs into `IntakeStore`; (3) duplicate `JobInfo` for active job in `ScannerStatus` | (1) `quarantined`/`document_count` (exit 2); (2) two distinct `IntakeRecord`s sharing one verified `originals/<sha256>`; (3) `failed`/`transport_error` (`Duplicate JobInfo`), `DELETE` sent |
| Malformed / oversized response | `tests/test_escl_pull.py` (`malformed_scanner_status`, `oversized_document`, byte budget), `tests/test_escl_protocol.py` (DTD/ENTITY/UTF-16/bad XML, post-create XML/size) | `tests/test_escl_conformance_failures.py`: simulator-native oversized `ScannerStatus` (> 1 MiB) at precheck; `201 Created` missing `Location` or foreign/traversal `Location` | `failed`/`transport_error` (exit 4), spool empty, unsafe URLs never followed |
| Job cleanup | `tests/test_escl_pull.py` (`DELETE` 404), `tests/test_escl_protocol.py` (`DELETE` 500, post-create failures), `tests/test_escl_recovery.py` (signals) | `tests/test_escl_conformance.py`: `DELETE` returning `200`, `202`, `204`, `404` on completed jobs; `tests/test_escl_conformance_failures.py`: post-create failures with a validated job URI and matching pin assert `DELETE`, while missing/unsafe `Location` and mid-job pin swap assert no `DELETE` HTTP request reaches the device | Exact `DELETE /eSCL/ScanJobs/<id>` attempted only with a validated job URI (`200`/`202`/`204`/`404` accepted, `500` fails closed and quarantines); skipped without a validated `Location` and can fail before reaching the device on transport or pin failure (operator cleanup may be required) |
| Certificate / pin failure | `tests/test_escl_pull.py` (wrong pin at precheck, zero HTTP requests), `tests/test_escl_protocol.py` (colon pin, TLS >= 1.2) | `mid_job_cert_swap` in `tests/test_escl_conformance_failures.py`: certificate changes after `POST /eSCL/ScanJobs` before next request; invalid pin / plain HTTP rejected locally | `failed`/`transport_error` (`Device certificate pin mismatch.`, exit 4), zero HTTP bytes sent on swapped certificate, spool empty |
| Neutral consumer (#186) | `tests/test_neutral_consumer.py` (direct fixture PDFs) | `tests/test_escl_conformance.py`: simulated eSCL duplex, blank-back, and mixed/long batches ingested and published via `examples/neutral_consumer.run` | `outcome="published"`, original hash unchanged, explicit page occurrence accounting verified with PDFium |

### Real-device evidence vs NOT_RUN

| Target | Status | Evidence / reason |
| --- | --- | --- |
| Epson WorkForce ES-C380W (`08.13.GS05PC`) — WebDAV T1, T3, T4, T7 & eSCL E1–E3, E6 (empty/loaded), Iceshelf dev trigger | **PASS (pilot profile)** | Device runs on 2026-10-26 (delivery options, WebDAV) and 2026-11-01; T5/T8 waived by owner ([ADR 0004](decisions/0004-pilot-operating-profile.md)); E4/E5 and standby half of E6 not exercised |
| Second scanner family (#191 criterion 4) | **NOT_RUN** | Blocked until the operator selects hardware, firmware, permitted access, and advertised scan options |
| Iceshelf adapter with second scanner family (#191 criterion 5, Iceshelf side) | **NOT_RUN** | Cross-repository integration; waits on #20 and real-device profile evidence |
