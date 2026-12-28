# CLI guide

The `iceshelf-capture` commands by task, each with the rules a caller needs. The
[README](../README.md) has the first run. What an application that embeds the package may rely
on is the [consumer contract](consumer-contract.md); the full contracts and their reasons are in
the [architecture reference](architecture.md). `iceshelf-capture` is the installed command; from a
checkout, prefix it with `uv run`.

| Task | Commands | Section |
| --- | --- | --- |
| Inventory one PDF, rotate, reorder, exclude pages | `iceshelf-capture inspect`, `iceshelf-capture plan create`, `iceshelf-capture apply` | [One input](#one-input-rotate-reorder-exclude) |
| Split and merge several inputs, lossless deskew | `iceshelf-capture plan compose`, `iceshelf-capture apply` | [Split and Merge](#split-and-merge) |
| Check a run, resume after an interruption | `iceshelf-capture status`, `iceshelf-capture apply --resume` | [Status and resume](#status-and-resume) |
| Measure storage use, age and retention holds | `iceshelf-capture storage-inventory` | [Storage inventory](#storage-inventory) |
| Check that this installation can run isolated work now | `iceshelf-capture readiness` | [Readiness](#readiness) |
| Secure deliveries from a spool directory | `iceshelf-capture ingest`, `iceshelf-capture watch` | [Spool intake](#spool-intake) |
| Hand scanner files to the spool | `iceshelf-capture promote`, `iceshelf-capture escl-pull`, `iceshelf-capture escl-queue`, `iceshelf-capture mail-receive` | [Scanner promoter](#scanner-promoter), [eSCL pull adapter](#escl-pull-adapter), [Scan-to-email receiver](#scan-to-email-receiver) |
| Read codes, zones, text, and geometry; propose a layout; add a text layer | `iceshelf-capture recognize`, `iceshelf-capture ink`, `iceshelf-capture propose`, `iceshelf-capture textlayer plan`, `iceshelf-capture textlayer apply` | [Recognition, OCR, and geometry](#recognition-ocr-and-geometry) |
| Error report and isolation mode of every command | `--error-format`, `--isolation` | [Errors and isolation](#errors-and-isolation) |
| Input limits, worker limits, PDF features | | [Limits and scope](#limits-and-scope) |

## One input: rotate, reorder, exclude

```bash
iceshelf-capture inspect work/sample.pdf --json
iceshelf-capture plan create work/sample.pdf --rotate 2:90 --output work/plan.json
iceshelf-capture apply work/plan.json --input work/sample.pdf --output-dir work/result
```

The sample of the [README quickstart](../README.md#quickstart) has three distinct synthetic
pages. Page 2 starts at 90 degrees and ends at 180 degrees. `--rotate 2:90` means **the second page, an additional 90 degrees clockwise**.
Repeat --rotate for additional pages. Existing plan and result targets are rejected;
use new names for another run.

To reorder and exclude pages explicitly:

```bash
iceshelf-capture plan create work/sample.pdf --order 3,2 --exclude '1:cover not needed' \
  --rotate 2:90 --output work/organized-plan.json
iceshelf-capture apply work/organized-plan.json --input work/sample.pdf --output-dir work/organized
```

`--order` uses 1-based **source** page numbers, including for `--rotate` after reordering.
Every source page must occur exactly once in the order or in a repeatable `--exclude PAGE:REASON`.
Without `--order`, non-excluded pages retain source order. Reasons are stripped, non-empty,
and at most 500 characters. Empty outputs, duplicates, missing pages, and rotation of excluded
pages are errors. Exclusion affects only the derivative, never the original.

Rotation-only creation still emits the unchanged `plan/1` contract. Supplying `--order` or
`--exclude` selects `plan/2` (rotations are optional); Apply accepts both and emits the matching
`manifest/1` or `manifest/2`. Both use the same `completion/1` receipt.

work/result contains result.pdf, plan.json, features.json, manifest.json, and COMPLETE. Treat a result
as completed only after validating its COMPLETE receipt, which binds the PDF/manifest
hashes and plan digest. A failed run may leave an incomplete directory; inspect it with status.
The provenance manifest records source pages, output mapping, exclusions, applied rotations,
and engine versions.

inspect --json, plan create, and apply emit JSON on stdout. Diagnostics use stderr.
Exit codes: 0 success, 1 processing error, 2 command-line usage error. `SIGTERM` ends a command
after it has removed its private staging directory, with exit code 143; the commands that handle the
signal themselves (`promote`, `ingest`, `mail-receive`, `escl-pull`, `escl-queue`) keep their own
behavior described below.

## Errors and isolation

A processing error is one line `Error: <message>` on stderr. A program that calls `iceshelf-capture` passes
the global option `--error-format json` before the command and reads one `error/1` JSON line
there instead: a stable `code`, the `action` it calls for (`correct`, `recover`, or `operator`),
the message, and a `context` without paths or document text. Exit codes and stdout are the same
in both formats. The codes are listed in the
[consumer contract](consumer-contract.md#error-codes). An `OUTPUT_INVALID` report names the
failed output check in its context, for example `{"check": "page_links"}`; the
[output checks](consumer-contract.md#output-checks) list every value.

```bash
iceshelf-capture --error-format json apply plan.json --input source.pdf --output-dir work/result
```

A failure of a Python call maps to the same stable codes through
`iceshelf_capture.diagnostics.error_report(exception)`.

`inspect`, `plan create`, and `apply` accept `--isolation [strict|limits-only]` (default strict).
Strict mode fails closed when sandbox prerequisites are unavailable. For **trusted local input
only**, explicitly use `--isolation limits-only` on each command; this prints
`Warning: limits-only isolation is for trusted local input only.` to stderr. It applies resource
limits and process supervision but does not isolate the filesystem or network. The manifest's
`engine_versions.isolation` records the mode used by Apply. Never use this weaker mode to
accept foreign uploads.

`plan compose`, `recognize`, `ink`, `propose`, the `textlayer` commands, and the scanner
commands `promote`, `escl-pull`, and `escl-queue` take the same option. Host prerequisites and container settings: [ADR 0002](decisions/0002-native-work-isolation.md)
and [deployment isolation](deployment-isolation.md).

## Split and Merge

Compose an ordered batch using repeated `--input` options (their order defines input numbers):

```bash
iceshelf-capture plan compose --input a.pdf --input b.pdf --layout layout.json --output plan.json
iceshelf-capture apply plan.json --input a.pdf --input b.pdf --output-dir out
```

For two three-page PDFs, an example `layout.json` is:

```json
{
  "schema_version": "layout/1",
  "outputs": [
    {"pages": ["1:3", "2:1@90", "1:1"]},
    {"pages": ["2:2", "2:3", "2:1+copy"]}
  ],
  "exclusions": [{"page": "1:2", "reason": "Unneeded cover"}]
}
```

`K:P` means input K, source page P (both 1-based); `@90`, `@180`, or `@270` adds
clockwise rotation. Every use after the first must have `+copy`; the first must not.
Every page instance must be used or explicitly excluded with a reason. Missing pages are
errors, never implicit exclusions. Passing the same PDF twice creates two distinct inputs.
Layouts are strict `layout/1` JSON, at most 1 MiB; existing plan files are never overwritten.
The resulting `plan/3` binds ordered input hashes, output occurrences, and exclusions with a
digest. Batches allow up to 32 inputs, 256 MiB total, 5,000 pages, and 100 outputs; per-input limits remain
128 MiB and 1,000 pages. `plan compose` accepts the same isolation options and emits JSON
`plan_file`/`plan_digest` on success, with diagnostics on stderr.

A `layout/2` adds an optional deskew suffix `~DEG` to a reference, for example `1:3@180~-1.25+copy`:
signed decimal degrees (0 < |DEG| ≤ 10, at most two decimals) of clockwise correction as the
page is displayed. Deskew applies only to scanned or hybrid pages without annotations.
For a nonzero deskew angle, compose and Apply reject any nonempty or malformed `/Annots`
with reason `annotations`, before classification or fitting; only an absent key or an empty
array passes. This covers every subtype, including URI links and unknown annotations.
Annotations are not transformed: wrapping only page streams would separate clickable areas
from visible markers. The earlier restriction on deskewing form widgets remains in place.
Compose also validates in an isolated worker that the page class fits, the original program
is balanced, and no ink would leave the CropBox, and rejects the layout naming the page
otherwise. Without fitting, a `layout/2` composes to a `plan/4`. Apply wraps the original
streams losslessly as `[P, originals..., S]` and publishes a
`manifest/4` with the angle, the matrix, and the P/S hashes per occurrence. `layout/1`,
`plan/3`, and `manifest/3` keep working unchanged.

When rotation would move ink outside the visible page, Compose fits the foreground by
uniformly scaling about the CropBox center. It uses the largest scale that fits within the
2 pt tolerance, rounded down to four decimals. The single lossless `cm` wrapper leaves page
size and boxes unchanged and adds no clipping.

`--min-fit-scale` defaults to 0.95 (at most 5 % smaller). It accepts [0.90, 1] with up to
four decimals. Use 1 for pure rotation or 0.98 for the previous limit. For example, with
`"1:1~2.2"` in a `layout/2` file, the following command allows a 5 % reduction.

```bash
iceshelf-capture plan compose --input scan.pdf --layout layout.json --min-fit-scale 0.95 --output plan.json
```

When any occurrence needs scaling, the plan records `deskew_scale` on every occurrence
and Apply records `scale` on each deskewed manifest page. The smallest scale selects
`plan/5` and `manifest/5` for [0.98, 1) or `plan/6` and `manifest/6` for [0.90, 0.98).
Apply verifies the stored scale without a floor option.

Compose reports every rejected page at once. In Python the `DeskewRejectedError`
(a `CaptureError`, exported from `iceshelf_capture.core`) carries `rejected`, a tuple of
`RejectedDeskew(reference, output_index, page_index, reason)` with `reason` one of
`page_class`, `unbalanced`, `uncertain_paper`, `truncation` (the page needs a scale below
the configured floor), or `annotations`. The CLI names the first page and counts further
rejections (exit 1, no completion receipt). A caller may remove only the rejected occurrences'
`~DEG` suffixes, preserving rotation and copy markers, and compose again. Non-deskewed
occurrences retain their existing annotation support. Fresh deskew verification independently
rejects an annotated source with `OUTPUT_INVALID`.

Apply support for plan/3 is delivered alongside composition as the execution slice of
S1b.2. It publishes `result-1.pdf`, `result-2.pdf`, etc., with
`manifest/3` and one `completion/2` receipt for the whole group. Treat the group as complete
only after validating `COMPLETE`; composition alone does not execute or publish PDFs.

## Status and resume

```bash
iceshelf-capture status work/result
iceshelf-capture status work/result --json
iceshelf-capture apply work/plan.json --input work/sample.pdf --output-dir work/result --resume
```

Status is read-only: it checks bounded JSON and streaming file hashes without parsing PDFs,
reserving the run, or cleaning up files. `--json` emits the strict `status/1` contract. Status exit codes:
**0** complete (verified COMPLETE receipt, manifest and outputs), **3** resumable (valid journal,
verified published files, no unexplained files), **4** blocked (fixed reason code), **1** processing
error; CLI usage errors remain **2**. Missing expected files are listed when a published plan
is available, otherwise the expected set is unknown. Staged-only files are not published results.
Status is not a transaction, but an active writer never makes a healthy run look `blocked`: while
another process holds the run lock, or the journal changes during the inspection, the answer is
the state that was read (`resumable` or a verified `complete`) or `resumable` with the reason
`writer_active` and without file lists. It means "read again later". A run that is really blocked
and has no writer is reported as `blocked` at once. To see a writer, status asks for
the lock of an existing lock file. It creates no file and takes no lock, so it never makes a
starting writer fail with `RUN_BUSY`. On a file system without open file description locks it cannot see
a writer, and only a change of the journal tells it that one is active.

`iceshelf-capture apply --resume` is delivered alongside status and only resumes unchanged runs: plan,
ordered inputs, engine versions, isolation and published hashes must still match. A completed
run cannot be resumed; changed runs need a new output directory. COMPLETE remains the only
success boundary, not the journal or a successful status invocation alone. The package
version is part of that identity: an interrupted run is finished by the installation that
started it, and a resume after an upgrade ends in `RESUME_MISMATCH` with the directory
unchanged. What a crash leaves at each step, restore from a backup, and the upgrade procedure
are in [recovery](recovery.md).

Future observation callers can use the write-once content-addressed store at
`.spcap/artifacts/<sha256>`. Its fsynced, append-only `artifact-index/1` records contain `key`
(`input_sha256`, 1-based `page_number`, `operation`, `engine_version`, `params_digest`),
`sha256`, and `size_bytes`. Blobs are bounded to 256 MiB and the index to 4 MiB; index writers
must hold the run writer lock. Status reports the index record count and unique missing/invalid
blob hashes and count. Missing or invalid blobs are visible, never silently recomputed.
`iceshelf-capture recognize --store` reuses per-page OCR results through this store. Since 0.1.0a21 an
entry is also bound to the PDFium build that rendered the page (#195): a result of one build
is not reused under another, and entries written by 0.1.0a20 or earlier are neither reused
nor deleted ([runtime compatibility](compatibility.md#supported-window)).

## Storage inventory

```bash
iceshelf-capture storage-inventory --intake-store /srv/intake --spool /srv/spool \
  --promotion-state /srv/promote --run /srv/jobs/selected/run \
  --recognition-store /srv/recognition
```

Supply at least one root. Pair the spool with its intake store to identify acknowledged
members from durable records. Repeat `--promotion-state`, `--run` or `--recognition-store`
for additional roots. A run means one Apply output directory, and a recognition store means
the workspace passed to `iceshelf-capture recognize --store`. Use `--max-entries N` to set the directory
entry budget for this invocation.

Stdout carries one `storage-inventory/1` JSON object with per-class file counts, bytes,
modification ages, hold reasons and observation gaps. Exit 0 means every requested class
was measured within scope, 3 means partial or unavailable coverage, and 1 means the request
could not be processed. The CLI reports usage errors with exit 2. An observed class can
still be held for a pending consumer, a missing receipt or an unresolved retention policy.
See [storage ownership and retention](storage-lifecycle.md) for coverage and capacity semantics.

## Readiness

```bash
iceshelf-capture readiness --json --directory /srv/spool --directory /srv/jobs \
  --min-free-bytes 2147483648 --ocr-language deu --ocr-language eng --ocr-language osd
```

`readiness` runs one synthetic job through the strict worker, reads the native engines inside
that worker, and writes, syncs, and removes one temporary file in each `--directory`. Repeat
`--directory` (at most 32) and `--ocr-language` (at most 16, unique Tesseract codes). Directories
need `--min-free-bytes`, the free space the host requires; Capture sets no default. Without
`--ocr-language` Tesseract is not checked; add `osd` when a recognition profile detects
orientation. `--timeout` (seconds, default 60, at most 600) bounds the whole command. The job
always runs strict, so the command has no `--isolation` option.

`--json` prints the `readiness/1` document. Without it the first line is `ready` or `not_ready`,
followed by one line per check such as `storage 2: failed (below_threshold)`. A directory or
language is named only by its number in the request. Exit codes: **0** ready, **3** not ready
(at least one check failed), **1** unexpected failure; usage errors exit **2** before any check
runs. Missing bubblewrap or language data, a crashing or hanging worker, or an unwritable
directory is a failed check with exit 3, also under `--error-format json`, not an error report.
The checks and reasons are listed in the [consumer contract](consumer-contract.md#readiness);
queue, lease, policy, and publication health are checks of the host.

## Spool intake

```bash
iceshelf-capture ingest /srv/spool --store /srv/intake          # one reconciliation round, JSON report
iceshelf-capture watch /srv/spool --store /srv/intake --interval 60
```

Producers deliver a single file by atomic rename into the spool (write `name.pdf.part`, then
rename), or a batch as a subdirectory whose `intake.json` (`intake/1`, ordered file list, written
last) marks it complete. Each round copies and hashes a stable snapshot, stores the bytes as
`originals/<sha256>` with an `intake-record/1`, and only then moves the source to
`SPOOL/acknowledged/<intake-id>/` and writes `intake-ack/1`. Nothing is parsed or deleted;
unknown file types are kept. `watch` uses inotify as a wake-up and reconciles periodically
anyway. Contract and recovery rules:
[architecture](architecture.md#spool-intake-s2b). `--min-age` is only a hint: it does not
protect against a producer that pauses while its file is still open.

By default the store is private to the writer (directories 0700, files 0600). `--group-read`
(both commands) makes the store root, `originals/`, and `intakes/` 0750 and the originals, records,
and acks 0640, so a reader in another UID can read it through a shared group. The code never sets a
GID: create the store root as a reader-group directory with the setgid bit (`chgrp readers`,
`chmod 2750`) so new entries inherit the group. `staging/` and `lock` stay private.

### Scanner promoter

```bash
iceshelf-capture promote /srv/scan-staging /srv/spool --state /srv/promote --quiet 30 \
  --max-consecutive-failures 3
```

A scanner that writes under the final name (the ES-C380W does) writes into a staging directory, never into
the spool. `iceshelf-capture promote` hands a scan over only after it observed the close, a quiet period
without delete, rename, write, or attribute change, an unchanged identity, and an isolated
`inspect`. Each scan reaches the spool as `scan-<id>/` with an `intake/1` manifest carrying the
inspected `sha256`, so intake secures exactly those bytes. Everything else is moved to
`STATE/quarantine/` with a `promote-receipt/2` under `STATE/receipts/`; a file present at start
or after an event-queue overflow is always quarantined (`unobserved_close`). Nothing is deleted
or overwritten; moving a quarantined file back into staging retries it. Staging, spool, and state
must share one local filesystem; without inotify or isolation the promoter refuses to run.
Inspection `WORKER_TIMEOUT` and `RESOURCE_LIMIT` failures quarantine the file as `inspect_failed`,
with the actual `error_code` in its receipt, then continue to the next file. The circuit breaker
stops with a non-zero exit after `--max-consecutive-failures` such quarantines (integer >= 1,
default 3), across rounds in one process. The limit-hitting file is quarantined before stopping.
Only a successfully promoted file resets the counter; input rejection, unstable files, and
idle rounds neither increment nor reset it. `INPUT_REJECTED` and application `CaptureError`
still quarantine as `inspect_failed` without counting; other isolation errors (including
`ISOLATION_UNAVAILABLE` and `WORKER_PROTOCOL`) stop immediately without moving that file.
Receipt readers accept existing `promote-receipt/1` files with no `error_code`; new receipts
use `/2` with an optional, nullable code. Upgrade external receipt readers before consuming `/2`;
no existing receipts are rewritten and the `intake/1` spool contract is unchanged.
The nested receipt in `escl-pull/1` reports and `escl-result/1` files also changes to
`schema_version: promote-receipt/2`, adding `error_code` (null when unset), without an outer
schema bump. Iceshelf's reader (`backend/app/capture/escl_requests.py`, `_ReportView`,
`extra="ignore"`) reads only `outcome` and `reason` from the nested report and is unaffected.
Rollback: an older binary cannot read `/2` receipts; a leftover `.promoting.json` blocks its
startup until resolved, so roll back only with no pending `promoting` receipts.

A WebDAV endpoint first uploads a placeholder and then renames the real file over it: the
placeholder is either replaced within the quiet period or quarantined (`empty` when it has no
bytes), and the real file is still promoted after its own quiet period. Before a quarantine is
recorded the promoter re-checks the moved file; a file that changed or was replaced in the
meantime is never recorded under the old reason.

```bash
iceshelf-capture promote /srv/scan-staging /srv/spool --state /srv/promote --check
```

`--check` performs real no-replace renames of a hidden probe from staging to the spool, to the
quarantine, and back, prints a `promote-check/1` report, and exits non-zero if any rename fails
(for example `EXDEV` across mounts). It promotes, quarantines, and recovers nothing. Run it
after deploying or changing the mounts; it takes the promoter's `STATE/lock`, so stop a running
promoter first (otherwise the startup checks fail). Details:
[architecture](architecture.md#scanner-promoter-s5b-23).

### eSCL pull adapter

```bash
iceshelf-capture escl-pull https://scanner.test /srv/spool --state /srv/escl-state \
  --pin 3f:a1:... --duplex --resolution 300 --color grayscale
```

The alternative delivery path pulls one job from an eSCL scanner over HTTPS with a pinned
certificate (no trust-on-first-use) and hands the PDF to the spool like the promoter, but only
with positive completion evidence from the device: job `Completed`, exactly one document, an
isolated `inspect`, a page count equal to the device's image count, and no jam, mispick, or
multipick state. Anything else is quarantined with a reason; an empty ADF or a panel cancel
writes nothing. It prints one `escl-pull/1` report; exit codes 0 promoted, 2 quarantined,
3 no document or refused, 4 failed, 5 another run holds the state directory. A `SIGINT` or
`SIGTERM` sent to the process stops a running job at once, also while the device holds
`NextDocument`: the job is deleted (bounded by `--timeout`) and the report is `failed` with
reason `transport_error`, exit code 4. Its error names the signal, and says so when the scan job
may remain on the device. A hand-over that has already started is finished and reported. eSCL has no authentication: restrict the scanner to the
host before use. Details:
[architecture](architecture.md#escl-pull-adapter-s5b-58).

Iceshelf starts scans without running the adapter through a file queue that runs as the
spool owner next to `iceshelf-capture watch`:

```bash
iceshelf-capture escl-queue /srv/escl/requests /srv/escl/results /srv/spool \
  --state /srv/escl-state --device-config /etc/iceshelf-capture/escl-devices.json --interval 2
```

`escl-devices.json` (`escl-devices/1` or `/2`) maps device aliases to the HTTPS URL, the
certificate pin, and the allowed options; a device URL or pin never comes from a request. Every
job requests an explicit scan region in 1/300 inch, A4 (2480 × 3508) unless `escl-devices/2`
sets a per-device `region` such as `{"width": 2480, "height": 7016}` for longer sheets;
`iceshelf-capture escl-pull --region a4|WIDTHxHEIGHT[+X+Y]` does the same for one job:

```json
{"schema_version": "escl-devices/1",
 "devices": {"office": {"url": "https://scanner.test", "pin": "3f:a1:...",
   "allowed": {"duplex": true, "resolutions": [200, 300], "colors": ["grayscale"]}}}}
```

A request is `REQUESTS/<uuid>.json` (`escl-request/1`: `request_id` equal to the file stem,
`device` alias, `options` with `duplex`, `resolution`, `color`, and `created_at`); write it under
a dot-file name and rename it. The queue runs requests oldest first, one at a time, and
publishes `RESULTS/<uuid>.json` (`escl-result/1`: outcome `promoted`, `quarantined`,
`no_document`, `refused`, `failed`, or `request_invalid`; the `escl-pull` exit code and report)
before it moves the request to `REQUESTS/done/`. It prints each result as one JSON line.
`--once` processes the pending requests and exits. See the
[queue contract](architecture.md#escl-request-queue-59).

### Scan-to-email receiver

```bash
pip install 'iceshelf-capture[mail]'
iceshelf-capture mail-receive --staging /srv/staging --state /srv/mail-state --listen 0.0.0.0:2525 \
  --tls-cert /etc/iceshelf-capture/mail.crt --tls-key /etc/iceshelf-capture/mail.key \
  --allow-client 192.0.2.10 --recipient scans@example.test --account-file /run/secrets/mail
```

The owner closed this path as not planned on 2026-11-05 (#67): the pilot does not use it, no
mail service runs, and the command stays in the package unused. It
receives the scanner's mail on the host and puts the one PDF attachment
into the promoter's staging directory; `iceshelf-capture promote` hands it to the spool like a WebDAV upload.
It accepts only the listed client address, STARTTLS, SMTP AUTH with the account file
(`login:password`), and exactly one recipient. A message must carry exactly one
`application/pdf` attachment of at most `--max-bytes` (default 30 MiB); anything else is
refused with a permanent SMTP error and a text-free `mail-receipt/1`. `250` means the PDF is
durable in staging under `mail-<time>-<id>.pdf` and its receipt is published in
`STATE/receipts`; each receipt is also printed as one JSON line. Logs never carry mail content.
The command needs the optional `mail` extra. Details:
[architecture](architecture.md#scan-to-email-receiver-s5b-67).

## Recognition, OCR, and geometry

Recognition records observations and never changes a document; changes follow only from an
explicit plan. A `recognition-profile/1` JSON selects the readers: `codes` (barcodes and
separator sheets), `zones` (form zones registered by anchors), `ocr` (Tesseract languages and
which page classes get OCR), and `geometry` (page orientation and skew).

```bash
iceshelf-capture recognize scan.pdf --profile profile.json --output observations.json [--store cache/]
iceshelf-capture ink scan.pdf --output ink.json                       # optional, for the blank-page rule
iceshelf-capture propose scan.pdf --observations observations.json --profile profile.json --output proposal.json --layout layout.json
iceshelf-capture plan compose --input scan.pdf --layout layout.json --output plan.json
iceshelf-capture apply plan.json --input scan.pdf --output-dir run
iceshelf-capture textlayer plan run --observations observations.json --profile profile.json --output layer.json
iceshelf-capture textlayer apply layer.json --run run --observations observations.json --output-dir searchable
```

- OCR uses the system Tesseract through an in-house binding inside the sandbox. Pages are
  classified as native, hybrid (scan with a text layer), scanned, or empty; by default only
  scanned pages get OCR. Pages turned by 90/180/270 degrees are recognized upright.
- `propose` turns separator codes, confident orientation, and confident skew into a layout;
  uncertain evidence produces a review item instead of a change.
- `"geometry": {"ocr_comparison": {}}` in the profile decides pages with an uncertain
  orientation, such as receipts, by reading them in the possible directions. The profile also
  needs `orientation` (on by default) and an `ocr` section, and only pages that OCR reads are
  compared
  ([rule and limits](architecture.md#comparing-ocr-readings-when-osd-is-uncertain-85)).
- The skew of a page is measured twice. When the measurements cannot confirm an angle, `propose`
  leaves the page as it is. It adds a notice for a page that it keeps and whose text source is
  `scanned` or `hybrid` without a review of its own (this needs an `ocr` section in the profile)
  ([rule and range](architecture.md#confirming-the-skew-with-a-second-measurement-88)).
- AI document boundaries (#68): `iceshelf-capture propose ... --boundary-policy policy.json --boundaries
  boundaries.json` (one `boundary-set/1` per input, in input order) adds model-produced
  boundary evidence under an owner policy (`boundary-policy/1`: threshold, exact approved
  producers, release and separator modes) and writes a `proposal/2`, or a `proposal/3` when a
  set is a `boundary-set/2`, which names the compared page and a reason for every undecided
  page (#146). Without a policy the output stays `proposal/1`. The core never calls a model;
  producers run elsewhere.
- Blank pages (#145, opt-in): `iceshelf-capture ink scan.pdf --output ink.json` measures each page's ink
  as numbers, and `iceshelf-capture propose ... --blank-policy blank.json --ink ink.json` (one `--ink` per
  input) turns a page that the `blank-policy/1` calls blank into an ordinary exclusion. The
  rule is one-sided: a kept blank page is harmless, a dropped page with content is not.
  Without both options nothing changes
  ([architecture](architecture.md#blank-pages-in-proposals-145)).
- Deskew is lossless (see `layout/2` above); no pixels are resampled, so it acts on rendering, not
  on the embedded scan image. Deskew proposals need an `ocr` section in the profile, because only
  OCR classifies a page as a scan; a profile with `geometry` alone measures skew but proposes none.
- `textlayer` writes `searchable-K.pdf` files with an invisible text layer into a new directory;
  hybrid pages keep their existing layer, and pages with low OCR confidence get none. A page
  with a line that cannot be read back (`unverifiable_text`), or with a font resource named
  `/SPCAPText` of its own (`reserved_font_resource`), is skipped as a whole. `ocr_truncated`
  marks a page with more text than the OCR bound allows.
- OCR text is not guaranteed verbatim. Ubuntu needs `tesseract-ocr`, `tesseract-ocr-deu`,
  `tesseract-ocr-eng`, and `tesseract-ocr-osd`. Details: [architecture](architecture.md).

## Limits and scope

- Inventory with SHA-256, input size, stable page IDs, MediaBox, and inherited rotation.
- Backward-compatible plan/1 rotations and plan/2 reorder/exclusion with canonical digests.
- 90/180/270-degree rotations without blanket rasterization.
- Apply validates schema, digest, input identity, page references, and complete mapping.
- A new output and provenance manifest; existing targets are not overwritten.
- The same operations as Python functions in `iceshelf_capture.core`; the supported imports
  are listed in the [consumer contract](consumer-contract.md#supported-python-imports).
- A synthetic, labeled test corpus with generators and PDFium checks in
  [corpus/](../corpus/README.md); generated PDFs stay out of Git.

The single-input commands accept one unencrypted PDF, up to 128 MiB and 1,000 pages. It preserves page
count/order for plan/1; plan/2 permits explicit reordering and reasoned exclusion, but no copies.
Both permit at most one rotation per output source page. Inputs must be fully delivered and
not concurrently written; use `iceshelf-capture ingest`/`iceshelf-capture watch` to secure spool deliveries first.

Native parsing runs only in bounded child processes; the parent core/CLI never imports pikepdf.
Apply verifies the output in a fresh child before publishing `COMPLETE`. Current resource limits:
CPU 30/31 seconds soft/hard, wall 60 seconds per child and 180 seconds per Apply, address space
1 GiB, output file 256 MiB, 64 open files, and no core dumps. Protocol requests/responses are
capped at 8 MiB and stderr at 16 KiB; worker diagnostics are sanitized stable error codes.
See [architecture](architecture.md#native-process-boundary-s2a--adr-0002) for the boundary.
Strict mode is implemented and exercised by the full test suite on Linux CI (bubblewrap,
seccomp, AppArmor `userns` profile for bwrap on Ubuntu). `iceshelf-capture inspect FILE --features` prints the
detected document features (`features/4`). Since 0.1.0a22, Python hosts can read the same typed
observations with `iceshelf_capture.core.inspect_features(path, isolation="strict")`. Signed PDFs
and portfolios are rejected on every rewrite, and XFA is rejected for reorder, exclusion, split,
and merge ([support matrix](pdf-support.md)).
AcroForm fields are kept on those paths since #19b.3: each output gets a rebuilt form for the
fields that still have a widget on its pages, behind a plan-aware gate; actions are removed and
recorded, and malformed, ambiguous, or unbounded forms are rejected. Optional content (layers) is kept on
those paths since #19b.2: each output gets rebuilt `/OCProperties` with the source's default
visibility, alternate configurations are removed and recorded, and malformed, ambiguous, or
conflicting layer settings are rejected. Outlines are rebuilt
for every output, and links to named destinations are rewritten to explicit page destinations;
an outline entry whose page is not in the output keeps
only its title when a child stays. What these paths cannot carry and the detection knows
(tags, attachments, document JavaScript, the destination name tree, lost outline entries,
metadata, page labels, output intents, dead internal links) is removed and recorded in each
run's `features.json` (`feature-report/5`), and a fresh worker verifies the output against
that report, the planned outline and optional content, and the source page geometry before
`COMPLETE`. The report includes a fixed list of catalog settings and a count of other lost entries
for each contributing source and output. The `uri_base` warning identifies a removed base
for relative links ([support matrix](pdf-support.md#catalog-losses)). Rotation alone keeps the whole document but removes a PDF/A claim.
Changed derivatives never claim that an original signature remains valid.
Outputs are normal PDF: Capture neither generates nor validates PDF/A, and a host that needs
PDF/A converts and validates the published output itself ([PDF/A](pdf-support.md#pdfa)).

Multiple-input Split/Merge is the S1b.2 slice described above. Status and controlled resume
are the S1b.3 slice. Barcodes, zones, OCR, the searchable derivative, orientation, and deskew are
the S1c slice. Spool intake is the S2b slice. The Iceshelf adapter and its REST routes live in
Iceshelf (S2c/S2d); this package provides the PDF-free planning functions they use. Crop,
perspective, dewarp, AI providers, and MCP remain roadmap work. The deterministic processing core needs no
GPU, database, credentials, model API, or network access. The scanner producers `iceshelf-capture escl-pull`
and `iceshelf-capture escl-queue` are installed commands outside that core and talk to the configured scanner
over HTTPS ([ADR 0004](decisions/0004-pilot-operating-profile.md), [eSCL pull adapter](#escl-pull-adapter));
`iceshelf-capture mail-receive` listens for the scanner's SMTP connections
([scan-to-email receiver](#scan-to-email-receiver)); the other commands make no network calls.

The import name is `iceshelf_capture` and the command is `iceshelf-capture`. Public registry availability
of the command name is not asserted; the package is not uploaded to any index
([ADR 0006](decisions/0006-public-release-as-iceshelf-capture.md)).
