# Consumer contract

Status: current, introduced with 0.1.0a20.
This page tells an application how to embed Iceshelf Capture: which imports and commands it may
rely on, who owns which state, and what each outcome of a run means. The boundary is decided
in [ADR 0001](decisions/0001-core-and-runtime.md) and
[ADR 0003](decisions/0003-smartpaper-ng-integration.md); artifact schemas are defined in the
[architecture reference](architecture.md#versioned-contracts), and source and tests win over this page.

Iceshelf is one consumer. [examples/neutral_consumer.py](../examples/neutral_consumer.py) is a
second, independent one; CI runs it from a freshly installed wheel outside the source tree.

## Responsibilities

| Capture owns | The host application owns |
| --- | --- |
| Reading a source into a bounded snapshot and inventorying it in an isolated worker | Users, authentication, tenants, and permissions |
| Plans with explicit page accounting and a digest | Where sources, work directories, and published documents are stored |
| The isolated transformation and its verification in a fresh worker | Scheduling, queues, leases, retries, progress display, and cancellation |
| The run directory: journal, outputs, `manifest.json`, `features.json`, `COMPLETE` | Policy: who may accept a plan, a proposal, or a feature removal |
| Observations and proposals (recognition, ink, boundaries) as evidence, never as decisions | Publication into its own store and the acknowledgement of that publication |
| Readiness of its own part: strict isolation, worker engines, writable storage ([Readiness](#readiness)) | Queue and lease health, policy availability, publication health, and the combined readiness of the installation |

Capture never modifies, moves, or deletes a source it was asked to process, and never replaces an
existing file. It has no database, no network access in the deterministic baseline, and no notion
of a user. Scanner intake (`ingest`, `watch`, `promote`, `escl-*`, `mail-receive`) is a separate
producer side with its own acknowledgement; see the [architecture](architecture.md#spool-intake-s2b).

## Supported Python imports

These names are the supported surface for hosts including Iceshelf and the neutral
consumer. `tests/test_consumer_contract.py` imports every name in this table and
fails when one disappears. Any other module or name (`native_*`, `_worker`, `worker_*`,
`isolation_linux`, `seccomp_linux`, `resume`, `journal`, `cli*`, and helpers with a leading
underscore) is internal and may change in any release.

| Module | Supported names | Use |
| --- | --- | --- |
| `iceshelf_capture` | `__version__` | Package version; bind it into the host's own job records |
| `iceshelf_capture.core` | `inspect_pdf`, `inspect_features`, `source_sha256`, `create_plan`, `plan_from_inventory`, `digest_plan`, `parse_plan`, `check_plan`, `plan_source_hashes`, `apply_plan`, `parse_layout`, `batch_plan_from_inventories`, `ingest_once`, `list_intakes`, `watch`, `canonical_json`, `sha256`, `write_new_json`, `CaptureError`, `DeskewRejectedError`, `RejectedDeskew` | Facade for inventory, single-input plans, PDF-free planning, intake, and exclusive JSON publication |
| `iceshelf_capture.errors` | `CaptureError`, `IsolationError`, `IsolationCode`, `DeskewRejectedError`, `RejectedDeskew`, `DeskewRejectionReason`, `ErrorCode`, `Action`, `CATALOGUE`, `OutputCheck`, `OUTPUT_CHECKS` | Error types and the `error/1` catalogue, see [Errors](#errors) |
| `iceshelf_capture.diagnostics` | `error_report`, `ErrorReport` | The `error/1` report of any exception a supported operation raised |
| `iceshelf_capture.limits` | `IsolationMode` | Type of the `isolation` argument |
| `iceshelf_capture.batch_compose` | `create_batch_plan`, `load_layout` | Compose a multi-input plan from PDFs and a layout |
| `iceshelf_capture.batch_execution` | `apply_batch_plan` | Apply or resume a `plan/3`–`plan/6` run |
| `iceshelf_capture.status` | `run_status`, `RunStatus` | Read-only state of a run directory (`status/1`) |
| `iceshelf_capture.readiness` | `check_readiness` | Readiness of the conditions Capture owns (`readiness/1`), see [Readiness](#readiness) |
| `iceshelf_capture.models_readiness` | `Readiness`, `ReadinessCheck`, `CheckName`, `ReadinessReason`, `READINESS_CHECKS`, `READINESS_REASONS` | The `readiness/1` report and its check and reason vocabularies |
| `iceshelf_capture.models` | `Inventory`, `Plan`, `PlanV2`, `Manifest`, `ManifestV2` | Single-input contracts |
| `iceshelf_capture.models_batch` | `Layout`, `LayoutV2`, `PlanV3`, `PlanV4`, `PlanV5`, `PlanV6`, `ManifestV3`, `ManifestV4`, `ManifestV5`, `ManifestV6`, `CompletionV2` | Batch contracts and the group receipt |
| `iceshelf_capture.feature_policy` | `check_features` | Apply the rewrite or composition policy to the observed source features |
| `iceshelf_capture.models_features` | `DocumentFeatures`, `DocumentFeaturesV4`, `FeatureReport`, `FeatureReportV1`, `FeatureReportV2`, `FeatureReportV3`, `FeatureReportV5` | Source-bound observations and the run's `features.json` report |
| `iceshelf_capture.recognition` | `recognize_pdf` | Codes, zones, OCR, and geometry observations |
| `iceshelf_capture.models_recognition` | `RecognitionProfile`, `load_profile`, `profile_digest` | Recognition profile |
| `iceshelf_capture.models_observation` | `ObservationSet`, `Observation`, `Engine` | Observation evidence |
| `iceshelf_capture.proposals` | `propose` | Split and rotation proposals from observations |
| `iceshelf_capture.models_proposal` | `Proposal`, `ProposalV2`, `ProposalV3` | Proposal contracts |
| `iceshelf_capture.proposal_boundaries` | `validate_set`, `digest` | Validate boundary evidence or hash a policy or evidence model's canonical JSON |
| `iceshelf_capture.models_boundary` | `Boundary`, `BoundaryV2`, `BoundarySetV2`, `BoundaryPolicy`, `Cue`, `Producer` | Boundary evidence and policy |
| `iceshelf_capture.blank_pages` | `measure_ink` | Ink evidence for the blank-page rule |
| `iceshelf_capture.models_blank` | `BlankPolicy`, `InkSet`, `PageInk` | Blank-page policy and evidence |
| `iceshelf_capture.page_images` | `render_page_image`, `RenderedPageImage`, `image_to_page_points`, `normalized_to_page_points` | One page as a bounded PNG from an isolated worker, and the conversion of its coordinates to `page-points/1`, see [Page image coordinates](#page-image-coordinates) |
| `iceshelf_capture.models_intake` | `INTAKE_ID_PATTERN`, `IntakeAck`, `IntakeFile`, `IntakeRecord` | Intake store records |
| `iceshelf_capture.escl_protocol` | `ScanRegion` | Validated scan region in units of 1/300 inch |
| `iceshelf_capture.models_escl` | `EsclReport` | Typed outcome of one eSCL pull (`escl-pull/1`) |
| `iceshelf_capture.escl_pull` | `escl_pull_report` | Report of one eSCL pull |
| `iceshelf_capture.escl_queue_models` | `Device`, `DeviceConfig` | eSCL device configuration |

Importing these modules loads no PDF library and opens no network connection: native code is
imported only inside the worker process. They need no Iceshelf package, web framework,
database driver, credential store, GPU, or model endpoint.

The supported commands are those of `iceshelf-capture --help`; their usage and exit codes are in the
[CLI guide](cli.md). A consumer in another language uses the CLI and the JSON artifacts,
and reads failures with `iceshelf-capture --error-format json` ([CLI error report](#cli-error-report)).

### Page image coordinates

Observations, cues, and other located evidence use `page-points/1`: PDF points in the page's
unrotated MediaBox space, origin at the top-left corner, y downward. A host that shows a rendered
page to a person or a vision model converts the positions it gets back with these functions:

- `image_to_page_points(image, x, y)` takes PNG pixel coordinates of a `RenderedPageImage`.
  They are continuous edge positions: 0 is the left or top edge, and `width_px` or `height_px`
  is the right or bottom edge.
- `normalized_to_page_points(image, x, y, base=1000)` takes coordinates in `[0, base]` on both
  axes, as many vision models return them.

Both return an `(x, y)` tuple and account for the CropBox offset and the page rotation. Do not
divide by `RenderedPageImage.scale` instead: the resized PNG rounds each axis separately, and
the functions use the exact ratio of each axis. A coordinate that is not finite, or a normalized
coordinate outside `[0, base]`, raises `ValueError`. Every wheel since 0.2.0a1 contains both
functions.

## Lifecycle of one job

1. **Accept a source.** The host stores a complete, closed file. Capture reads it and returns
   an `inventory/1` whose SHA-256 identifies the bytes (`inspect_pdf`, `iceshelf-capture inspect`).
   For an independent hash, `source_sha256(path)` streams a regular source of 1 byte to 128 MiB
   from one read-only descriptor, including when the path is a symlink to a regular file.
   Empty, oversized and non-regular inputs that can be opened raise `INPUT_REJECTED`.
   File-open and read failures keep their OS error.
2. **Plan.** Build a plan from the inventory (`plan_from_inventory`, `batch_plan_from_inventories`)
   or from the files (`create_plan`, `create_batch_plan`, `iceshelf-capture plan`). Every source page appears
   in the output or in an exclusion with a reason; a page used twice needs an explicit `+copy`.
   Optional evidence (`recognize_pdf`, `measure_ink`, `propose`) only suggests a layout.
3. **Review.** A plan that left the process (stored, edited, or received from a client) goes
   through `parse_plan`, which checks structure and digest, and `check_plan` against inventories
   that an isolated worker produced for the current bytes. Whether a plan may run is host policy.
4. **Apply.** `apply_plan` or `apply_batch_plan` validates again, reserves a new run directory,
   transforms in one worker, verifies in a fresh worker, and publishes outputs, `plan.json`,
   `features.json`, `manifest.json`, and last `COMPLETE`. The call is synchronous.
5. **Verify.** `run_status` (or `iceshelf-capture status`) reports `complete`, `resumable`, or `blocked`.
   A result is accepted only in state `complete`, and the host binds what it publishes to the
   hashes in `COMPLETE`.
6. **Publish and acknowledge.** Copying the output into the host's store and recording that
   this happened are host steps. Capture's receipt says processing is durable; it does not say
   that a downstream system has the document.

## Outcomes a consumer must handle

| Situation | What Capture does | What the host does |
| --- | --- | --- |
| Output directory exists with no journal | Status reports `blocked` with `journal_missing`. A starting writer shows this state only until it holds its lock, then `resumable` with `writer_active` | Stop the job and its retries under the host lease. Preserve the directory and follow the [reservation runbook](recovery.md#a-run-directory-without-a-journal) |
| Source changed after planning | `check_plan` and Apply reject with `PLAN_STALE`; no run directory is created | Inspect again and create a new plan |
| Plan edited without a new digest | `parse_plan` and Apply reject with `PLAN_INVALID` | Create a new plan; never patch a digest |
| Unsupported or unsafe PDF | `INPUT_REJECTED`, or `UNSUPPORTED_FEATURE` with a message naming the feature; see the [support matrix](pdf-support.md) | Report to the user; no retry helps |
| Process killed or failed during Apply, or its outcome is unknown | Usually the run has no `COMPLETE` and status is `resumable` or `blocked`. A kill after the receipt was published leaves a `complete` run | Read `run_status` first. For `resumable`, call Apply with `resume=True` and the same plan, sources, package and engine versions, isolation mode, and limits. For `complete`, continue with publication |
| Interrupted run after a package upgrade, or resumed with another plan or source | `RESUME_MISMATCH`: the run identity binds plan, sources, limits, isolation mode, and the package and engine versions | Resume with the original request and installation, or start a new run in a new directory |
| Run is `blocked` | Nothing is changed; the status `reason` is a fixed code such as `unexpected_file` or `hash_mismatch`, and a resume is rejected with `RUN_BLOCKED` | Stop and involve an operator; do not publish |
| Another process is working on the run | Apply is rejected with `RUN_BUSY`; status answers `resumable` (with the reason `writer_active` where it could not read a settled state) or a verified `complete`, never `blocked`; nothing is changed | Wait for the other process, then read `run_status` |
| Run is already `complete` | A second Apply is rejected and nothing is rewritten: with `resume=True` as `RUN_COMPLETE` (a `CaptureError`), without it as `OUTPUT_EXISTS` (a `FileExistsError`, because the directory exists) | Check `run_status` first; do not apply again; publish from the existing run |
| Timeout or resource limit in a worker | `WORKER_TIMEOUT` or `RESOURCE_LIMIT`; no receipt | Host policy. A repeat does the same bounded work; after a failed Apply read `run_status` first |
| Publication step failed or its outcome is unknown | Nothing: the run stays `complete` | Repeat the host's own idempotent publication from the receipt hashes |

Two properties follow from this table. A completed run is immutable, so resuming it is an error
and not a no-op; a host makes its own step idempotent by checking the state first. And output
bytes are not stable across runs: they depend on the time at which a run writes them (the PDF
document ID). Two runs of one plan usually differ; in a measurement they were equal exactly when
both wrote within the same second. Identity therefore comes from the receipt of one run, never
from applying the same plan again.

Cancellation and progress are host concerns. Apply has no callback and no cancel call; a host
that needs to stop a job ends the process. That is safe: `COMPLETE` is the only success boundary,
and a run without it is never a result. `iceshelf-capture` removes its private staging directory
when it receives `SIGTERM` (exit code 143). A host that calls the library in its own process
handles `SIGTERM` itself, for example by raising `SystemExit`: with Python's default action the
copy of the input stays in the temporary directory. `SIGKILL` always leaves it.
[Recovery](recovery.md) lists every durable step of a job with its owner, what a crash there
leaves, and the procedures for a crash, an I/O failure, a restore, and an upgrade.

## Errors

Every failure of a supported operation has a stable code from the `error/1` catalogue. A consumer decides by
the code, never by the message or the exception class name.

| Type | Stable information | Meaning |
| --- | --- | --- |
| `CaptureError` | `code`, `context` | A rejected input, plan, or destination. It is a `ValueError`; without a more specific code it reports `REJECTED` |
| `IsolationError` | `code`: one of `IsolationCode`; `detail`, `context` (for `OUTPUT_INVALID` always `check`, see [Output checks](#output-checks)) | Failure at the worker boundary; the message is fixed text without paths or document content |
| `DeskewRejectedError` | `code` `DESKEW_REJECTED`; `rejected`: a tuple of `RejectedDeskew`, each with reference, output and page index, and reason | Deskew of the listed pages was rejected; drop it for exactly those pages and plan again |

All three derive from `CaptureError`, keep their inheritance, and survive pickling with code and
context. Exception types did not change with the codes: operating-system failures are still not
wrapped, so Apply without `resume` on an existing run directory raises `FileExistsError` and a
missing or unreadable file an `OSError`. Validating a JSON document with one of the supported
models raises pydantic's `ValidationError`; so does a plan model that fails revalidation inside
`check_plan` or Apply, and that one is reported as `PLAN_INVALID` like a plan file.

`iceshelf_capture.diagnostics.error_report(exception)` therefore classifies every exception of
a supported operation, including those three foreign kinds, and returns an `ErrorReport`:
`code`, `action`, a bounded `message` for people, and `context`. The context holds only numbers
and fixed vocabulary: the number of a stale batch input, the rejected deskew pages, the failed
output check, the locations and error types of a schema failure, an errno name, or an exception
type name. It never holds a
path, document text, a rejected value, or text a caller supplied. A host maps `code` into its own
job, HTTP, or UI contract; the function needs no host types.

### Error codes

`action` says who resolves the failure. `correct`: the requester changes the input, plan, or
request, and the unchanged request fails again. `recover`: the host follows the recovery
procedure of the run directory. `operator`: the installation or the host.

No code and no action says that Apply or a publication is safe to repeat. After a failed Apply
the run directory decides what happened: read `run_status` before any further Apply, whatever the
code was. A consumer that meets a code it does not know falls back to its `action`.

| Code | Action | Meaning |
| --- | --- | --- |
| `REJECTED` | `correct` | The request, an argument, or supplied evidence was rejected and no more specific code applies |
| `SCHEMA_INVALID` | `correct` | A JSON document other than a plan (layout, profile, policy, evidence) does not match its schema or size bound; context `issues` and `total` for a `ValidationError` |
| `PLAN_INVALID` | `correct` | The plan is malformed, exceeds a bound, has a wrong digest, or violates page accounting. Create a new plan |
| `PLAN_STALE` | `correct` | The given sources are not the ones the plan was made for, by number or content; context `input` names the batch input. Inspect again and create a new plan |
| `UNSUPPORTED_FEATURE` | `correct` | The PDF uses a feature that this operation cannot keep, merge, or transform |
| `DESKEW_REJECTED` | `correct` | The deskew of one or more pages was rejected; context `rejected` lists them when the plan was composed |
| `INPUT_REJECTED` | `correct` | The source is non-regular, outside the size bounds, encrypted, or rejected by the isolated parser |
| `WORKER_TIMEOUT` | `correct` | The bounded work exceeded its time limit. The same request repeats the same bounded work |
| `RESOURCE_LIMIT` | `correct` | The bounded work exceeded a memory, CPU, file-size, or pixel limit. The same request fails again |
| `OUTPUT_EXISTS` | `recover` | The destination exists and nothing was overwritten. For a run directory read its status; for another file (a plan, a proposal, a layout) choose a new destination |
| `RUN_COMPLETE` | `recover` | The run is complete, verified by the status check, and immutable. Continue from its receipt; do not apply again |
| `RUN_BUSY` | `recover` | Another process holds the run directory. Wait for it and read the run status |
| `RESUME_MISMATCH` | `recover` | Resume was asked with another plan, source set, limits, isolation mode, or package and engine versions than the run started with |
| `RUN_BLOCKED` | `operator` | The run directory is missing its journal, inconsistent, changed from outside, or records a completion without valid evidence. Nothing was changed; do not publish from it |
| `IO_ERROR` | `operator` | The operating system refused a file operation; context `errno` is the errno name |
| `ISOLATION_UNAVAILABLE` | `operator` | Strict isolation cannot be established on this host. Context `{"worker":"unsupported_installation"}` identifies a worker installation rejected before native work starts |
| `OCR_UNAVAILABLE` | `operator` | Text recognition is not usable on this host: the requested language data or the glyphless font is missing, or the engine library is not installed or does not start. The document was not judged. A language that the profile should not name ends here as well |
| `WORKER_CRASH` | `operator` | The isolated worker failed without a classified result. Context `worker` is `internal_error` or `os_error` when the worker ran and reported the failure itself, and absent when the process died or could not be started |
| `WORKER_PROTOCOL` | `operator` | The request to or the response from the isolated worker was invalid |
| `OUTPUT_INVALID` | `operator` | The produced output failed verification; no result was published. Context `check` names the output check that failed, see [Output checks](#output-checks) |
| `INTERNAL` | `operator` | An unexpected error outside the catalogue; context `type` is the exception type name |

`OCR_UNAVAILABLE` is new in 0.2.0a5 (#76). Missing language data, a missing glyphless font, and an
engine that does not start were `INPUT_REJECTED` with the action `correct` before, which blamed the
document; a missing engine library was `WORKER_CRASH`. A consumer that does not know the code yet
falls back to `operator`.

The seven older isolation codes keep their names and meaning. `WORKER_CRASH` still covers both an
abnormal worker exit and an error the worker could not classify, so a consumer that maps it
needs no change; the context `worker` separates the two. An internal error is deterministic for
the same input and installation, while an abnormal exit can be a kill from outside. A new code is a compatible addition
to `error/1`; removing a code or changing its meaning needs `error/2`. Scanner intake keeps its
own vocabularies and is not part of this catalogue beyond `REJECTED`: the `reason` of a run
status (`status/1`), of promoter and mail receipts, and of eSCL reports.

### Output checks

Since 0.1.0a23, every `OUTPUT_INVALID` names the output check that rejected the output in
context `check`, for example `{"check": "deskew_foreground"}`. Each place that raises
`OUTPUT_INVALID` has exactly one value, and the value is the same whether the check ran in the
parent process or in an isolated worker, in `strict` and in `limits-only`. It is one value of the
fixed vocabulary below (`OUTPUT_CHECKS` in `iceshelf_capture.errors`, typed as `OutputCheck`)
and never a path, document text, document structure, or text a caller supplied.
`OUTPUT_INVALID` has no `detail`.

The check tells an operator which verification to look at; the code and the action still decide.
A consumer keeps mapping `OUTPUT_INVALID` by its code and logs or stores the check next to it.
The vocabulary is part of `error/1`: a new value is a compatible addition, so a consumer that
meets a value it does not know handles it as any other `OUTPUT_INVALID`. Renaming or removing a
value, or changing its meaning, needs `error/2`. Parent and worker come from one installed
package: a worker answer with a value outside the vocabulary, without a check, or with a check
for another code is refused as `WORKER_PROTOCOL`.

| Check | Meaning |
| --- | --- |
| `output_size` | An output file is empty or larger than the file-size limit. |
| `output_unreadable` | The fresh verification worker could not read an output as a PDF. |
| `output_pages` | An output's pages, rotations, or page digests differ from the plan. |
| `batch_verification` | The verification worker did not return one result per output. |
| `feature_evidence` | The verification evidence of an output is incomplete. |
| `page_geometry` | An output page's boxes differ from its source page. |
| `page_links` | An output page's links differ from the expected links. |
| `document_features` | An output's document features, form, layers, or outline differ. |
| `stray_objects` | An output keeps a stale form object, an annotation copy, or the catalog of a source. |
| `feature_removals` | The transform's removals differ from the planned feature report. |
| `feature_report` | A run's features.json differs from the report of this Apply. |
| `annotation_copy` | Copying a page's annotations or link targets lost an entry. |
| `form_actions` | Removing form actions exceeded the action depth bound. |
| `form_write` | The written form fields or widgets differ from the planned form. |
| `deskew_provenance` | Deskew records differ from the deskewed output pages. |
| `deskew_annotations` | A deskewed page's source page has annotations. |
| `deskew_wrapper` | A deskewed page is not its source content inside the deskew wrapper. |
| `deskew_preservation` | A deskewed page's boxes, rotation, or resources differ. |
| `deskew_foreground` | A deskewed page's foreground does not map onto its source page. |
| `deskew_crop` | A deskewed page's foreground lies outside its visible area. |
| `textlayer_source` | The text-layer source differs from its text-layer plan. |
| `textlayer_font` | The text-layer font differs from the planned font. |
| `textlayer_page_state` | A page program is unbalanced or exceeds the instruction bound. |
| `textlayer_program` | A generated text-layer program differs from the planned one. |
| `textlayer_structure` | A text-layer page differs from its source page plus the layer. |
| `textlayer_preservation` | The text layer changed the catalog, a page, or a resource. |
| `textlayer_placement` | Extracted text does not lie on its planned position. |
| `textlayer_text` | Extracted text misses a planned line. |
| `object_graph_bound` | A compared PDF object graph exceeds the traversal bound. |
| `raster_size` | A rendered page raster differs from its computed page geometry. |
| `raster_empty` | A rendered page raster has no pixels. |

### CLI error report

By default a failed command prints one line `Error: <message>` to stderr and exits with code 1.
With the global option `iceshelf-capture --error-format json <command> ...` that line is replaced by the
`error/1` report as one line of ASCII JSON:

```json
{"schema_version": "error/1", "code": "PLAN_STALE", "action": "correct", "message": "Input 2 differs from the plan's source snapshot.", "context": {"input": 2}}
```

- The report is the last line of stderr. A warning, such as the one for `limits-only`, is a
  text line before it. A one-shot command that fails this way writes nothing to stdout.
- Exit codes, successful output, and the default text format are unchanged. Commands that
  report a state on stdout with their own exit code (`status`, `readiness`, `promote --check`,
  `escl-pull`, `propose` with a review) do so in both formats; that is not an error report.
- An unexpected exception is reported as `INTERNAL` with its type name only. In the default
  format it still ends in a traceback.
- Usage errors of the argument parser keep exit code 2 and their text form in both formats:
  they are raised before a command runs.

## Readiness

Status: current, introduced with 0.1.0a26.
`iceshelf_capture.readiness.check_readiness(directories, *, min_free_bytes, ocr_languages,
timeout)` and [`iceshelf-capture readiness`](cli.md#readiness) report whether this installation can run
Capture's isolated work now. A running process or a healthy HTTP endpoint is not readiness:
the check runs one real job.

- **Isolation.** One synthetic one-page PDF, fixed bytes inside the package, runs through the
  worker launcher that document jobs use, always in `strict` mode. The worker reads its own
  confinement: the seccomp filter, no-new-privileges, no capabilities, a user namespace of its
  own, and the loopback interface as its only network. The calling process imports no PDF or
  imaging library.
- **Engines.** In the same worker pypdfium2, pikepdf, and zxing-cpp must lie in the ranges
  this package declares, PDFium must be a supported build
  ([runtime compatibility](compatibility.md#supported-window)) that renders the page, QPDF
  opens it, and zxing-cpp scans an image. With `ocr_languages` Tesseract 5 initializes with
  exactly those languages, and the data of each must be present; request `osd` as well when a
  recognition profile detects orientation. `engines` lists the identities the worker read as
  `Engine` evidence: `pdfium` with its build `origin`, `pypdfium2`, `pikepdf`, `qpdf`,
  `zxing-cpp`, and `tesseract` with the languages it loaded and the SHA-256 of each one's data.
- **Storage.** Each named directory takes one new file
  `.iceshelf-capture-readiness-<random>` that is created exclusively, written, synced, and
  removed, and the directory is synced after it.
  Nothing else in the directory is opened. The space available to unprivileged users must be
  at least `min_free_bytes`. Capture sets no threshold: directories need one, chosen by the
  host for its own jobs.
- **Bounds.** `timeout` (seconds above 0, at most 600, default 60) bounds the whole call. The
  worker and the directories are checked concurrently; what has not finished by then is
  `worker_timeout` or `storage_timeout`. The budget is measured after staging the synthetic job:
  no worker starts after the deadline, and a running worker's process group is ended at it. A
  write test blocked in a system call cannot be interrupted, so it keeps running and keeps its
  place: a later call for the same absolute path waits for it instead of starting another. A
  call accepts only a write test that started during the call: one from an earlier call holds a
  descriptor of the directory that was at the path then, which a rename or a new mount may have
  replaced, so the later call runs its own write test once the earlier one has finished. The
  blocked test removes its file once the system call returns while the process runs. At most 32
  write tests and 8 readiness jobs are outstanding in a process; a check that finds its limit
  reached is `probe_limit`, so a host that calls readiness periodically against a hung
  filesystem holds at most one thread, two descriptors, and one temporary file per directory. A
  `.iceshelf-capture-readiness-` file left after an exit holds only zeros and may be deleted
  ([wheels before `0.2.0a1`](rollout.md#crossing-the-rename) used another prefix). A missing
  prerequisite, a crashing or hanging worker, an unwritable directory, or a thread the host
  cannot start is a check with a reason, never an exception. Only malformed arguments raise
  `CaptureError` with code `REJECTED`, before any check runs: at most 32 directories, at most 16
  unique Tesseract codes, and a whole-number threshold.

The host owns everything else that makes an installation ready: queue and lease health, policy
availability, publication health, and its own process or endpoint health
([ADR 0003](decisions/0003-smartpaper-ng-integration.md)). It is ready when this report is
`ready` and its own checks pass. Each call starts one worker, so a host calls it at start and
at the interval of its own readiness probe, not per request.

### readiness/1

`status` is `ready` exactly when no check failed; a skipped check does not make an installation
not ready. `checks` come in a fixed order: `isolation`, `pdfium`, `qpdf`, `zxing`, `tesseract`,
then one `tessdata` check per requested language and one `storage` check per directory, in
request order. `target` is the 1-based number of that language or directory in the request and
`null` for the other checks, so the report never names a path. A check's `status` is `ok`,
`failed`, or `skipped`; its `reason` is `null` when it passed and otherwise a value of the
[reason table](#readiness-reasons) that applies to that check. `package_version` is the
installed `__version__`. When isolation fails, the engine checks are skipped and `engines` is
empty:

```json
{
  "schema_version": "readiness/1",
  "status": "not_ready",
  "package_version": "0.2.0a5",
  "checks": [
    {"check": "isolation", "target": null, "status": "failed", "reason": "isolation_unavailable"},
    {"check": "pdfium", "target": null, "status": "skipped", "reason": "no_worker_result"},
    {"check": "qpdf", "target": null, "status": "skipped", "reason": "no_worker_result"},
    {"check": "zxing", "target": null, "status": "skipped", "reason": "no_worker_result"},
    {"check": "tesseract", "target": null, "status": "skipped", "reason": "no_worker_result"},
    {"check": "tessdata", "target": 1, "status": "skipped", "reason": "no_worker_result"},
    {"check": "storage", "target": 1, "status": "ok", "reason": null},
    {"check": "storage", "target": 2, "status": "failed", "reason": "below_threshold"}
  ],
  "engines": []
}
```

A host decides on `status` and reads the reasons of failed checks for its operator. A new check
or reason is a compatible addition announced here; renaming or removing a value, or changing
its meaning, needs `readiness/2`. `tests/test_readiness_contract.py` pins the fields and both
tables below against the code.

### Readiness checks

| Check | Meaning |
| --- | --- |
| `isolation` | One synthetic job ran through the normal worker launcher in strict isolation, and the worker observed its own confinement. |
| `pdfium` | pypdfium2 is in the declared range, PDFium is a supported build, and it rendered the job's page. |
| `qpdf` | pikepdf is in the declared range and opened the job's input through QPDF. |
| `zxing` | zxing-cpp is in the declared range and scanned an image in the worker. |
| `tesseract` | Tesseract 5 initialized with every requested OCR language. |
| `tessdata` | The language data of one requested OCR language is present. |
| `storage` | One named directory took a synced temporary file and has the requested free space. |

### Readiness reasons

| Reason | Status | Checks | Meaning |
| --- | --- | --- | --- |
| `isolation_unavailable` | `failed` | `isolation` | Strict isolation cannot be established: bubblewrap, user namespaces, or libseccomp are missing or denied. |
| `installation_mismatch` | `failed` | `isolation` | The strict worker resolves other Python packages than the caller. |
| `isolation_not_enforced` | `failed` | `isolation` | The worker ran without its seccomp filter, no-new-privileges flag, dropped capabilities, user namespace, or loopback-only network. |
| `worker_timeout` | `failed` | `isolation` | The worker did not answer within the timeout. |
| `worker_crash` | `failed` | `isolation` | The worker ended abnormally or failed without a classified result. |
| `worker_resource_limit` | `failed` | `isolation` | The worker exceeded a CPU, memory, or file-size limit. |
| `worker_protocol` | `failed` | `isolation` | The request to or the response from the worker was invalid. |
| `worker_failed` | `failed` | `isolation` | The job failed for another reason, for example while staging its input. |
| `no_worker_result` | `skipped` | `pdfium`, `qpdf`, `zxing`, `tesseract`, `tessdata` | Not checked, because the worker returned no result. |
| `not_requested` | `skipped` | `tesseract` | No OCR language was requested. |
| `engine_unavailable` | `failed` | `pdfium`, `qpdf`, `zxing`, `tesseract` | The engine could not be loaded in the worker. |
| `engine_failed` | `failed` | `pdfium`, `qpdf`, `zxing`, `tesseract` | The engine loaded but failed the job: open, render, scan, or initialization. |
| `version_unsupported` | `failed` | `pdfium`, `qpdf`, `zxing` | The installed binding is outside the range this package declares, or its version cannot be read. |
| `build_unsupported` | `failed` | `pdfium` | The PDFium binary has an origin or feature flags outside the supported window. |
| `tessdata_missing` | `failed` | `tesseract`, `tessdata` | Language data of a requested OCR language is missing. |
| `directory_missing` | `failed` | `storage` | The directory does not exist. |
| `not_a_directory` | `failed` | `storage` | The path or one of its parents is not a directory. |
| `not_writable` | `failed` | `storage` | A temporary file cannot be created or synced in it. |
| `no_space` | `failed` | `storage` | Writing or syncing the temporary file failed for lack of space or quota. |
| `below_threshold` | `failed` | `storage` | The space available to unprivileged users is below the requested threshold. |
| `io_error` | `failed` | `storage` | Another operating-system error, including a temporary file it could not remove. |
| `storage_timeout` | `failed` | `storage` | The write test, or one still running for the directory from an earlier call, did not finish within the timeout. |
| `probe_limit` | `failed` | `isolation`, `storage` | Not run, because earlier readiness probes that are still running reached their limit. |

## Versions and compatibility

- Every JSON artifact carries `schema_version`, and loaders dispatch on it. Unknown versions are
  rejected. The [contract table](architecture.md#versioned-contracts) lists what is emitted and
  which older versions stay readable.
- The plan digest is defined over Python's JSON serialization, not RFC 8785. A consumer in
  another language validates a plan with `iceshelf-capture` instead of recomputing the digest.
- A supported name or schema changes only with a package version and a note in this file and in
  the CLI guide or architecture reference, as the
  [change triggers](../CONTRIBUTING.md#change-triggers) require. Older schema versions stay
  readable for status; emitted versions change only with a new schema version.
- The host pins an exact wheel by hash and records `__version__` with its jobs. An interrupted
  run is finished before the pin moves, or abandoned in favor of a new run.
- Supported Python versions, native dependency versions, and isolation prerequisites are in
  [Runtime compatibility](compatibility.md).

### Orientation comparison in 0.2.0a5

`recognition-profile/1` accepts the optional `geometry.ocr_comparison` section
(`min_characters`, `min_confidence`, `min_difference`). It decides a page whose OSD result is
uncertain by comparing OCR readings ([rule and limits](architecture.md#comparing-ocr-readings-when-osd-is-uncertain-85)).
It is off unless the profile names it.

- Existing profiles keep their digest, and stored observations and proposals stay valid. Entries of
  a recognition store stay readable, but `0.2.0a5` does not reuse those of older versions (#74).
- With the section, an `orientation` observation can carry `orientation_comparison`. A consumer
  with strict models of its own accepts the field before it enables the option. The OSD fields
  keep their raw values: `orientation_confidence` below the threshold with an empty `review`
  means that the comparison decided the page, and `orientation_comparison.orientation_degrees`
  is the correction.
- `propose` and the text-layer plan check the observations of such a profile again: `propose` for
  every page it keeps (separator sheets and blank pages are excluded before), the text-layer plan
  for every page of the set. If the orientation or a due comparison is missing there, or contradicts
  its page, the set is refused. So is a set with observations of a page that its `pages` do not name.
- A page with extreme box coordinates, whose page points cannot carry single pixels, is not
  compared; its orientation stays uncertain, as without the option.
- 0.2.0a4 and older reject such a profile and such observations.
- Recognition takes longer for uncertain pages, because they are read up to three times.

### Text layers in 0.2.0a5

The schema versions stay the same; two additions can appear in new text-layer plans and
manifests, and a consumer with strict models of its own accepts them before upgrading:

- `ocr_truncated: true` on a page whose OCR output hit its bound (#72). Text beyond the bound
  is missing in the text layer. The field is absent on every other page, so all other plans
  and manifests keep their bytes and digests.
- The skip reasons `unverifiable_text` and `reserved_font_resource` (#73). Such a page made
  Apply fail before; now it keeps its place without a text layer and the other pages get theirs.

A plan with such a page that an earlier version made and that was not applied yet is rejected
with `PLAN_STALE`; create a new plan. All other stored plans stay valid. See the
[text-layer decisions](architecture.md).

### Skew with a second measurement after 0.2.0a5

Every `skew` observation of a measured page carries `skew_comparison` with the angle of the layout
analysis, the angle of a row profile, and how clear the profile is (rule `skew-comparison/1`). The
field is additive: stored observations without it stay valid, and no profile digest changes. What a
consumer sees differently:

- A turned page that was reported as `0.0` or without text lines now gets its angle, or no angle
  and a review text. `propose` never blocks on a page without an angle. It adds a notice for a page
  that it keeps and whose text source is `scanned` or `hybrid` without a review of its own. Other
  pages, and all pages of a profile without `ocr`, get neither a skew correction nor a notice, as
  before.
- `propose` and the text-layer plan reject a stored set whose angle does not follow from its
  `skew_comparison` or belongs to a page that the set does not name, also on a page that the
  proposal excludes, and one with an angle on a page whose recognition is `incomplete`.
- The range in which pages with three or more full text lines are measured is −10° to 10°, within
  0.3°, on synthetic pages. `max_skew_degrees` (default 5) still limits what is proposed.
- Cached recognition results of earlier versions are recognized again.
- 0.2.0a5 and older reject observations with the field, and a consumer with strict models of its
  own accepts it before upgrading.

See [confirming the skew](architecture.md#confirming-the-skew-with-a-second-measurement-88).

### Deskew fitting in 0.2.0a3

`create_batch_plan(paths, layout, min_fit_scale=0.95)` allows a uniform reduction of up
to 5 % for deskew. The hard range is [0.90, 1] with at most four decimals. Invalid values
raise `CaptureError` before any worker starts. Use 1 for pure rotation or 0.98 for the
0.2.0a2 limit. A page that still cannot fit reports `truncation`.

Before upgrading, accept `plan/6` and `manifest/6`. Compose selects them only when at
least one occurrence needs a scale below 0.98. A smaller reduction keeps `plan/5` and
`manifest/5`, and pure rotation keeps `plan/4` and `manifest/4`. Existing artifacts stay
readable and plan digests are unchanged. Apply verifies the scale stored in the plan
without consulting the caller's setting. See [deskew fitting](architecture.md#fit-instead-of-reject-71).

Since 0.2.0a3, Compose samples the outer extent of the foreground pixels: the four outer
corners of each foreground row. 0.2.0a2 sampled only the top-left corner of the first and last
pixel. The fitted scale of a boundary page, whose ink limits the rotation at the right or
bottom edge, for example, can therefore be lower than with 0.2.0a2. Such a page can get a
slightly smaller `deskew_scale`, a fitted plan instead of a pure rotation, or `plan/6` instead
of `plan/5`, so do not expect equal plans when both versions compose the same input.

Stored plans keep loading unchanged, with the same digest. Apply uses the same sampling to
check the stored scale. It can therefore reject a plan that 0.2.0a2 composed for a boundary
page and that was not applied yet, with `DESKEW_REJECTED` and before a run directory exists.
Create a new plan in that case.

### Migrating feature inspection to 0.1.0a22

Use `iceshelf_capture.core.inspect_features(path, isolation="strict")` in place of the
internal `pdf_io._snapshot` and `worker_runner.inventory_snapshot_result` calls used by older
hosts. It returns a source-bound `DocumentFeaturesV4` (`features/4`) from the same bounded,
isolated inspection as `iceshelf-capture inspect FILE --features`. This model extends `DocumentFeatures`
with catalog observations. Use `DocumentFeatures` for stored `features/1`–`features/3`
observations. Missing or misbound worker observations
raise `WORKER_PROTOCOL`. The new `core.source_sha256` supports a separate streaming hash
without starting a worker.

For composition, inspect one source at a time in the submitted order. A host with a specific
form outcome can classify `features.form_problem == "invalid_or_unbounded"` on that source.
Then call `feature_policy.check_features(features, rewrite_only=False)` before inspecting
the next source, so an earlier unsupported input keeps its rejection. A `plan/1` rewrite can
preserve malformed forms. Pass its observations directly to `check_features` with
`rewrite_only=True`. The policy reports `UNSUPPORTED_FEATURE` for a rejected feature.
Planning and Apply also check layout-dependent compatibility on the actual inputs.

Read a run's `features.json` by its `schema_version`. Version 0.1.0a22 writes
`feature-report/5` (`FeatureReportV5`). `FeatureReport` still reads `feature-report/4`.
Since 0.2.0a5 a `feature-report/5` whose inputs lack any field that the writer always emits is
refused (#75); before, a missing field read as "feature absent". Reports of the writer and their
bytes are unchanged, and `features/1` to `features/3` keep their defaults.
After validating a version 5 report, `report.matches_catalog_plan(plan)` returns whether its
catalog losses cover the contributing input/output pairs for that plan. `run_status` also
checks the plan digest, ordered sources and the evidence bound by the run.

Run the [import check](../scripts/check_consumer_imports.py) at wheel handover with the candidate
wheel's interpreter and the host's exact source checkout.

```bash
python -I /path/to/capture/scripts/check_consumer_imports.py /path/to/iceshelf/backend/app
```

The script compares direct Python imports against this table and the installed wheel. It
reports the wheel version and exits nonzero for an unsupported import, a missing wheel symbol
or an empty scan. It parses the supplied host sources offline. Runtime behavior, including
dynamic imports and policy decisions, needs the host's integration tests.

Iceshelf's `backend/app` at `04a45d81` uses 53 distinct names. During a handover to 0.1.0a21 the two
internal inspection imports are still present. Migrate the adapter to `inspect_features` with
the 0.1.0a22 pin, then repeat the check on that host revision.

## What a consumer can and cannot rely on

Required for every use: Linux, and for the default `strict` isolation bubblewrap, user
namespaces, and libseccomp ([ADR 0002](decisions/0002-native-work-isolation.md),
[deployment](deployment-isolation.md)). `limits-only` is for trusted local input during
development and is not a production mode. OCR needs Tesseract with its language data. The `mail`
extra is needed only for `iceshelf-capture mail-receive`.

Not promised: arbitrary PDF preservation (the [support matrix](pdf-support.md) lists supported,
rejected and unverified features, and `features.json` records losses within its documented
coverage), sanitized output, other operating systems for strict isolation, any scanner beyond
the measured profiles, or
automatic release based on AI evidence.

[examples/error_report_smoke.py](../examples/error_report_smoke.py) drives the CLI this way for a
changed source, an edited plan, a second Apply, the resume of a complete run, and a missing
source, and checks each report; CI runs it from a freshly installed wheel on Python 3.12 and 3.14.

## Reference consumer

`examples/neutral_consumer.py SOURCE.pdf WORKDIR` plays a host with its own work directory,
document store, and acknowledgements. It holds an exclusive lease on the work directory for the
whole start. It hashes the bounded original before starting work and again before publication.
It excludes one page with a reason, repeats another as an explicit copy, accepts the result only
through `run_status` and the receipt hashes, publishes once, and continues correctly when it is started again on the same directory. Its tests cover a
changed source, a tampered plan, an encrypted and a missing input, an interrupted and resumed
run, an interrupted publication, a blocked run, and the rejection of a second Apply ([tests/test_neutral_consumer.py](../tests/test_neutral_consumer.py)).

A failed start prints one line with the `stage` that failed (`lease`, `accept`, `review`, `process`,
`verify`, or `publish`) and either the `error/1` code and action or the reason the host stopped.
The function `checkpoint` marks each durable host step and does nothing; the recovery tests
replace it to end the process or to fail at exactly that step ([Recovery](recovery.md)).

### Checking an installed wheel

Three scripts check an installed wheel outside the source tree, with any PDF of at least three
pages:

```bash
python examples/native_smoke.py sample.pdf --ocr eng      # inspect, ink, page image, OCR
python examples/neutral_consumer.py sample.pdf hostdir    # plan, apply, receipt, publication
python examples/error_report_smoke.py sample.pdf emptydir # error codes through the CLI
```

Each prints one JSON line and exits with 0 only on success. `hostdir` and `emptydir` are
existing directories, and the PDF lies outside them. CI runs the three on Python 3.12 and 3.14
in fresh installations of the built wheel.
