# Architecture and data contract

Current scope: local single-input and ordered-batch PDF organization plus local spool intake.
Iceshelf consumes a pinned wheel behind its scan lane, shipped disabled
([ADR 0003](decisions/0003-smartpaper-ng-integration.md)).

## System boundaries

`iceshelf_capture.models` defines the shared data contracts. `core` is a thin public facade:
`pdf_io` handles bounded snapshots and delegates inventory to a child; `native_ops` resolves
rotations, inventories, and transforms PDFs inside the child only. `planning` creates and
validates plans and their digests; `execution` orchestrates Apply; `publication` owns canonical JSON
and exclusive JSON publication. Existing public imports from `core` remain valid.
`cli` adapts these functions. The core knows no web app,
database, tenants, or cloud providers. Iceshelf pins a versioned wheel by hash and uses
its own permissions, storage, and PostgreSQL jobs through an adapter (ADR 0003). The planning
rules also run without a PDF: `plan_from_inventory`, `batch_plan_from_inventories` (layout/1),
`parse_plan`, `parse_layout`, `check_plan`, and `plan_source_hashes` take inventories or bytes,
so the CLI and the adapter build and check plans with the same code. `parse_plan` checks only structure and digest; a caller that
accepts a client plan runs `check_plan` against the inventories the isolated worker published.
`core` also exports `DeskewRejectedError` and `RejectedDeskew`, the structured rejection of
`create_batch_plan` for a `layout/2` (all rejected pages with reference, output and page index,
and reason code; see "Fit instead of reject" below).
PDF/OCR dependencies belong in a separate scan worker; models run in their own runtimes.

CLI errors go through one renderer (`cli_errors`, #91): a validation error shows only its
location and error type, never the rejected value; each location part is resolved against the
declared project model (`safe_validation`) and appears only when it names a declared field,
alias, or schema tag, otherwise as `<value>` (submitted dictionary keys, extra keys, and tags are
input). An `OSError` shows its errno name only, without the path. The eSCL queue's device
configuration and request errors and the `/DR` form-resource conflict use the same rules.
Typer usage errors (exit 2) are unchanged. The eSCL pull report's `error` follows the same rule
(#94): an `OSError` appears as its errno name and an `IsolationError` as its code.
The same renderer feeds the `error/1` report (#187): every `CaptureError` carries a `code` from
the catalogue in `errors` and a `context` of numbers and fixed vocabulary, `diagnostics.error_report`
also classifies `ValidationError`, `OSError`, and unexpected exceptions, and
`iceshelf-capture --error-format json` prints that report as the last line of stderr instead of the `Error:`
line ([consumer contract](consumer-contract.md#errors)). Exception types, exit codes, and the
text format are unchanged.

Python remains the main language. Go is an option for a later remote ingress agent,
Rust for a measured specialized bottleneck. Node.js offers no sufficient reason for a
second runtime for the current Python/OCR core. This is a project decision,
not a general performance-comparison verdict.

## Versioned contracts

| Artifact | Contract |
| --- | --- |
| Inventory `inventory/1` | SHA-256 of the entire input, byte size, page count, IDs, MediaBox, effective rotation |
| Readiness `readiness/1` | Capture's part of an installation's readiness: strict isolation proven by one synthetic worker job, the engines that job used, and writable storage with a caller-chosen free-space threshold, as fixed checks with a status and a reason from a fixed vocabulary; from `readiness.check_readiness` and `iceshelf-capture readiness` (#25, 0.1.0a26). The [consumer contract](consumer-contract.md#readiness) lists the checks and reasons |
| Error report `error/1` | A failed operation as `code`, `action` (`correct`, `recover`, `operator`), bounded `message`, and safe `context`; from `diagnostics.error_report` and `iceshelf-capture --error-format json` (#187, 0.1.0a20). New codes are compatible additions; the [catalogue](consumer-contract.md#error-codes) is authoritative |
| Feature report `feature-report/5` | `features.json` of every plan/1–6 run records catalog losses by input and output (#199) alongside the input features and every recorded removal (feature, input, output file, and output pages for dead links); `outline_items` records partial outline loss (#19b.1), `optional_content_configs` dropped alternate layer configurations (#19b.2), `form_actions` removed field or widget actions and `form_fields` fields without a widget in the output (#19b.3, 0.1.0a8); journaled like plan.json and manifest.json and published before them (#19a.2). `feature-report/1` (0.1.0a3), `/2` (0.1.0a4), and `/3` (0.1.0a5–a7) and `/4` stay readable for status |
| Features `features/4` | Separate from inventory/1: document-level PDF features of one input (signatures, forms, XFA, structure tree, optional content, attachments, JavaScript, outlines, named destinations, page labels, output intents, portfolio, PDF/A claim, metadata) plus pages with named-destination links or page actions (#19a); `/2` adds `optional_content_configs` and `optional_content_problem` (#19b.2); `/3` adds `form_problem` (#19b.3). `/4` adds fixed catalog kinds and an unknown-entry count. Versions 1–3 remain readable. Form fields in /1 and /2 reject composition |
| SourcePage ID | `sha256:<inputhash>:page:<1-based source page>`; independent of the path |
| Occurrence ID | `output-1:page:<1-based output page>`; scoped within the respective plan |
| Plan `plan/1` | One source, explicit rotations, complete identity mapping, digest (unchanged) |
| Ink `ink-set/1`, rule `blank-policy/1` | Per-page ink numbers and the explicit blank-page limits, opt-in on `propose` ([section](#blank-pages-in-proposals-145)) |
| Plan `plan/2` | One source, explicit output order, reasoned exclusions, optional rotations, digest |
| Operation | `rotate_page`, stable SourcePage ID, delta 90/180/270 clockwise |
| Manifest `manifest/1` | Source, plan digest, result hash, mapping, before/delta/after, engine versions |
| Manifest `manifest/2` | Same fields as manifest/1, plus excluded source IDs, source page numbers, reasons |
| Layout `layout/1` | Human composition request: ordered outputs of `K:P[@90\|180\|270][+copy]` references, reasoned exclusions |
| Layout `layout/2` | layout/1 plus an optional `~DEG` deskew suffix per reference (0 < \|DEG\| ≤ 10, ≤ 2 decimals) |
| Plan `plan/3` | Ordered multi-input plan: inputs, outputs, occurrences (rotation, copy), exclusions, digest |
| Plan `plan/4` | plan/3 plus per-occurrence `deskew_degrees` (0 = none; signed display-clockwise degrees) |
| Plan `plan/5` | plan/4 plus per-occurrence `deskew_scale` (1 = none; bounded to [0.98, 1] at four decimals; below 1 only with a nonzero angle); emitted when the smallest scale is in [0.98, 1) (#71) |
| Plan `plan/6` | Same fields as plan/5 with the hard range [0.90, 1] at four decimals. Compose emits it when any scale is below 0.98 (#49) |
| Manifest `manifest/3` | Plan digest, ordered inputs, per-output results, reasoned exclusions, engine versions |
| Manifest `manifest/4` | manifest/3 plus per-occurrence deskew angle, user-space matrix, and P/S SHA-256 |
| Manifest `manifest/5` | manifest/4 with the fit `scale` in every deskew record, bounded to [0.98, 1] (#71) |
| Manifest `manifest/6` | Same fields as manifest/5 with `scale` in [0.90, 1]. Apply emits it for plan/6 (#49) |
| Receipt `completion/1` | `COMPLETE` with plan digest and hashes of result PDF and manifest |
| Text-layer plan `textlayer-plan/1-3` | Searchable-derivative plans; byte-identical to their pre-deskew serialization |
| Text-layer plan `textlayer-plan/4` | textlayer-plan/3 plus per-page deskew provenance (angle, matrix, P/S SHA-256) |
| Text-layer manifest `textlayer-manifest/4` | textlayer-manifest/3 plus the same per-page deskew provenance |

MediaBox values are PDF points before rotation is applied. The slice does not describe
normalized pixel geometry, CropBox, or zone coordinates. Page references are local
identities; do not provide a publicly queryable cross-tenant hash lookup.

The plan digest is SHA-256 over the UTF-8 JSON without `plan_digest`: keys sorted,
no whitespace, no ASCII escaping, no NaN. Array order remains part of the
contract. This is a Python JSON contract for both plan versions, not a claim of RFC 8785/JCS.
The digest detects changes but is neither a digital signature nor an authorization.
A changed plan is created as a new plan, later as a revision with its own acceptance.

### plan/2 accounting and dispatch

`Plan` and `Manifest` retain their schema-1 fields and meanings. `PlanV2` and `ManifestV2`
are separate models. JSON loading uses a `schema_version`-discriminated union; unknown
versions fail validation. Rotation-only CLI creation remains byte-compatible with plan/1.
Supplying `--order` or `--exclude` selects plan/2. Python callers use `create_plan` with
keyword-only `order` (a tuple of source page numbers) and/or `exclusions` (number/reason
pairs); `None` means absent, while an explicit empty tuple still selects plan/2.

plan/2 contains `source`, `output_mapping`, `exclusions`, `rotations`, and `plan_digest`.
Each ordered mapping has a stable `source_page_id`, contiguous `output_page_number` from 1,
and `occurrence_id` equal to `output-1:page:<output_page_number>`. Output must be non-empty.
Each exclusion has `operation: "exclude_page"`, `source_page_id`, and a reason stripped of
surrounding whitespace, containing 1–500 characters. Rotations use the unchanged `RotatePage`
model; the tuple may be empty and each target must appear in the output at most once.

At creation and again at Apply, every inventoried source page must appear exactly once
across the output mapping and exclusions. Unknown IDs, duplicates, contradictory assignments,
missing pages, rotations of excluded pages, and inconsistent occurrence numbering are rejected.
Missing pages are never implicit exclusions; copies are not supported. Human CLI numbers
always refer to the original source, not the reordered output. Without `--order`, remaining
pages retain source order. With `--order`, all non-excluded pages must be explicitly listed.

Apply builds a new PDF for plan/2, appending source pages in mapped order and setting absolute
rotations from each source's resolved inherited rotation plus its requested delta. manifest/2
records output occurrences as before and an `excluded` tuple of `source_page_id`,
`source_page_number`, and normalized `reason`. Both versions retain completion/1 unchanged.

In the local CLI slice, Apply is the explicit execution decision. Before creating the
output directory, it checks input identity, digest, and domain references. The
original bytes are read into a bounded in-memory snapshot and processed from it;
the input path is not reopened for the transformation.

`output_dir` must be new and have an existing parent path. It is reserved exclusively.
The PDF is written to a temporary file and structurally rechecked; PDF/JSON artifacts
are published via exclusive hardlinks, `COMPLETE` last.
The local filesystem path must support hardlinks. Existing files, directories,
and symlinks are rejected. On errors an incomplete directory may remain.
It must not be adopted as a result without a valid receipt. One writing process
per workspace; protection against a second malicious process in the same directory and
power-loss durability are not demonstrated properties here. Verify hashes on adoption.

The post-check in the core validates page count and rotation. PDFium content tests
additionally check the synthetic corpus but do not prove universal content integrity.
Document-level PDF features are detected by the isolated inventory as a separate
`features/4` record (`native_features`, bounded and cycle-safe: field trees, `/Parent` chains,
action `/Next` chains, and nested form XObjects have depth and node caps, and exceeding a cap
counts the feature as present; the PDF/A claim is read from the
`http://www.aiim.org/pdfa/ns/id/` namespace rather than a prefix, via bounded Expat parsing
with 1 MiB encoded and decoded caps, depth 32, 4096 nodes, and DTDs, entity
declarations, and external entities refused, so
malformed, refused, or undecidable XMP counts as a PDF/A claim).
`feature_policy` rejects, with one message naming every offending feature, signatures and
portfolios on every rewrite path and, for plan/2–6, XFA, malformed, ambiguous, or unbounded forms
(`form_problem`), and malformed, ambiguous, or unbounded optional content
(`optional_content_problem`). Well-formed AcroForm fields and optional content are not rejected
outright: they are kept by the plan-aware preservation described in the AcroForm and optional
content sections below (#19b.2, #19b.3). Only legacy `features/1` and `/2` records, which carry no
form evidence, still reject forms. Links to named destinations are accepted since #19b.1. The gate runs at plan creation from a PDF and at apply and resume
before any run directory exists; the PDF-free planning functions do not gate, apply does.
Text-layer runs are not gated: they only read plan/3–6 outputs whose inputs already passed.
The [support matrix](pdf-support.md) lists what is supported, rejected, and not yet
verified. Encrypted PDFs and PDFs needing repair are rejected.

What passes the gate but cannot be carried is removed and recorded (#19a.2). plan/2–6 do not
transfer source catalog entries; the structure tree, attachments, document JavaScript and
OpenAction, the destination name tree (`named_destinations`), page labels, output intents, and
metadata are recorded as removals for every output that contains a page of that input. The
worker (`native_feature_cleanup`) also removes `/StructParents` and `/StructParent` and every Link
whose target (`/Dest`, `/A` GoTo, or a `/Next` chain) is not a page of the same output;
a target page copied more than once resolves to its first occurrence. Since #19b.1
a named target (legacy `/Dests` Name or `/Names /Dests`
String, resolved with a bounded lookup in `native_outline`) counts like an explicit one and is
rewritten to an explicit array in the output (`native_link_rewrite`); an unresolvable name is a
dead link. Outlines are rebuilt per output: `outline_planning.plan_outline` maps each entry to the
first output occurrence of its page, keeps an entry without such a page only as a title when a
descendant stays, never copies actions, appends merged inputs in order of first appearance, and
names the inputs that lost or detargeted an entry (`outline_items`). An outline beyond the
bounds (1024 entries, depth 32, 256-character titles, cycles, malformed links) is dropped whole
and recorded as `outlines`; so is the outline of an output whose merged outline would exceed
1024 entries (reported as `outline_items` for every contributing input). Outline evidence
(`InventoryResult.outline`: depth, title, target, open state, the destination view normalized to
four decimals, whether the item carries a non-GoTo action, and whether its named destination stayed
`unresolved` at a bound) crosses only the worker protocol;
titles are never written to reports. The writer builds every destination by value from that
evidence and never writes an action; a kept entry whose action was dropped or whose destination is
`unresolved` counts as `outline_items`.
Verification responses carry only `outline_digest`, a sha256 over the evidence,
so a batch of outputs does not grow with titles. Named-destination resolution counts each shared
`/Names` array once and stops after 16384 pairs; a name longer than the indexed key bound is
undecided, not absent. One resolver serves a whole inventory. plan/1 removes a PDF/A
claim by deleting Root `/Metadata` and nothing else. Every plan/1–6 run publishes
`features.json` (`feature-report/5`, with [catalog losses](pdf-support.md#catalog-losses) for each contributing input and output; versions 1–4 stay readable for status) before
`manifest.json` and `COMPLETE`. A fresh worker
(`feature_verification`) re-observes every output, fresh or resumed: each page's boxes
(Media, Crop, Bleed, Trim, Art, with inheritance) and UserUnit must equal the mapped source
page; plan/2–6 outputs must carry none of the removed or rejected features, dead links, named
links, or structure references, and their outline must equal the planned outline exactly;
their optional content must match the planned optional content (#19b.2, see below);
plan/1 outputs must keep every input feature and the outline, except the PDF/A claim; and
the report must equal both the worker's transform evidence and this re-observation. Any
mismatch is `OUTPUT_INVALID` before `COMPLETE`. Page-level actions (URI, JavaScript, page `/AA`)
survive; outputs are never described as sanitized. Runs started by an earlier version cannot be
resumed (the started identity binds the package version, so a 0.1.0a2 or 0.1.0a3 run is blocked
with "run identity differs"); `iceshelf-capture status` still reports completed historical runs, including
their `feature-report/1`. The process boundary below is required before upload operation; broader
PDF-feature fidelity checks remain future work.

Optional content in plan/2–6 (#19b.2): the isolated
inventory walks every place a page can reference a layer (content `/Properties`, Form XObjects
recursively, annotation appearances in every state, patterns, shadings, soft masks, Type 3 font
resources, `/OC` on annotations and XObjects, membership dictionaries with `/OCGs` and `/VE`,
inherited page resources) within node and byte budgets (1 MiB of evidence per document);
exceeding a budget, a malformed or missing `/OCProperties`, `/BaseState /Unchanged`, or a group in
both `/ON` and `/OFF` sets `optional_content_problem` and the policy gate rejects the plan. The pure
planner `plan_optional_content` (shared by the writing child and the verifying parent) builds one
`/OCProperties` per output: the reachable groups in order of each input's first appearance, a
default configuration with `/BaseState /ON` and an explicit `/OFF` list that reproduces each
group's source default, and `/Order`, `/RBGroups`, `/Locked`, and `/AS` filtered to those groups;
merged inputs whose `/Intent` or `/ListMode` differ fail before `COMPLETE`. Worker evidence binds
every reference site (a page-relative path through resource names, annotation index, and
appearance state) to its group or membership dictionary, so swapping layers between sites is
detected; the fresh worker's digest must equal the planned one.

AcroForm fields in plan/2–6 (#19b.3): the isolated
inventory records digest-only form evidence (per terminal field the partial-name digests, the
effective inherited type, flags, value, default, `/DA`, `/Opt`, `/Q`, `/MaxLen`, and its widgets
with page, position among the page's widgets, `/Rect`, `/F`, `/AS`, appearance and `/MK`
digests, and a kept in-document GoTo target; per document `/NeedAppearances` and `/DR`
resources). Malformed or unbounded forms, orphan widgets, and `/Page` objects reachable outside
the page tree set `form_problem`. The pure planner `plan_form` is the plan-aware gate at plan
creation, apply, and resume: it rejects repeated pages and deskew on pages with widgets, shared
root field names across merged inputs, split check box or radio groups (and radio groups whose
`/Opt` order would change), and `/DR` or `/NeedAppearances` conflicts. The child rebuilds each
output's form from that plan: ancestors as plain `/T`/`/Kids` nodes, terminal fields with their
effective attributes, merged field widgets kept merged, `/P` set to the output page, every action
other than a retargeted in-document GoTo removed with `/AA`, `/Next`, and `/CO`; the copied
`/Parent` chains become unreachable. The fresh worker's form digest must equal the planned one.
Hybrid XFA and digital signatures stay rejected.

### layout/1 → plan/3 composition (S1b.2)

`models_batch` defines the separate batch contracts; plan/1 and plan/2 remain unchanged.
`batch_compose.load_layout` reads at most 1 MiB of strict `layout/1` JSON. Each ordered output
lists human references `K:P` (at most four digits per number), optionally followed by
`@90|180|270` and then `+copy`. Invalid layouts use a fixed diagnostic without input values.
Exclusions contain `page: "K:P"` and a non-empty reason of at most 500 characters.
The CLI adapter `cli_batch` registers `plan compose`, using repeated `--input` options in order.

`create_batch_plan` snapshots each input and inventories it in its own isolated worker,
checks cumulative bytes before parsing the next snapshot and pages after each inventory,
and translates the layout to `plan/3`. Inputs are `input-K` with source
hash, size, and page count; identical bytes supplied twice remain separate input instances.
Occurrences `output-J:page:N` reference `input-K:page:P`, recording rotation delta and copy
status; ordered outputs are `output-J`, with fixed names `result-J.pdf`. Out-of-range references
fail explicitly. `digest_batch_plan` binds the complete ordered mapping and exclusions, and
`validate_batch_plan` checks the completed plan before it is returned. Every source page
instance must be used or explicitly excluded; only second and later uses require a copy marker.
Missing pages, unmarked duplicates, copies on first use, and conflicting exclusions fail.

The batch limits are 32 inputs, 100 outputs, 256 MiB total input bytes, and 5,000 total
input/output pages; the per-input limits remain 128 MiB and 1,000 pages. The total byte cap
matches the 256 MiB per-output RLIMIT_FSIZE and parent output read cap, so a merge is not
inherently larger than the output budget. Copies or PDF rewriting can still grow past that
budget and must fail without COMPLETE. `write_new_json` publishes the plan
exclusively. Composition does not execute it. The accompanying execution slice accepts
`iceshelf-capture apply plan.json --input a.pdf --input b.pdf --output-dir out`, validates ordered sources,
and publishes a `manifest/3` and a single `completion/2` receipt after all outputs are verified.
An incomplete group has no `COMPLETE`.

### plan/3 execution and group completion (S1b.2)

The S1b.2 contract adds `plan/3`, `manifest/3`, and
`completion/2` without changing plan/1–2 or their Python `plan_adapter`.
`batch_execution.apply_batch_plan` accepts the ordered input paths. It snapshots each input
with the existing bounded reader, inventories each in its own worker, and validates the digest,
source identities, accounting, copies, and limits before exclusively reserving the output directory.
It also constructs and bounds the transform request before reserving that directory.
Inputs are instances (`input-<k>:page:<n>`), so identical bytes supplied twice remain distinct.

One `transform_batch` worker receives `batch_plan`, `expected_inventories`, `input_paths`, and
`output_paths` (plus `input_path` equal to the first input for the common wire envelope). Strict
mode binds all inputs read-only as `/job/input-<k>.pdf` and individually precreated writable
outputs as `/job/output-<j>.pdf`. The child re-inventories every input and validates the complete
plan before writing. Each output is a new PDF with pages appended in occurrence order and
absolute resolved rotations, including explicitly declared copies. Existing request/response
byte caps, resource limits, and per-Apply wall deadline still apply; no parent native import is added.

All outputs are inventoried in one fresh verification worker, separate from transformation;
the parent compares page count, rotations, file hashes/sizes, and per-page content digests.
Inventory workers return digests alongside inventory/1, which remains unchanged. A page digest
is SHA-256 over the ordered decoded content stream bytes (concatenated for an array), followed
by canonical JSON of its four float MediaBox coordinates. The verification worker computes the
same digest for each output page; `apply_batch_plan` compares it with the mapped source input
instance/page digest. A mismatch raises `OUTPUT_INVALID` and prevents COMPLETE. This does not
cover referenced resources or prove universal PDF-feature fidelity. Only after all outputs pass does it publish `result-<j>.pdf` via temporary files and
exclusive links, then `plan.json`, then `manifest.json`. manifest/3 records ordered inputs,
per-output hashes/counts and applied occurrences (input ID, source page, rotations, copy marker),
reasoned exclusions, and engine/isolation versions. **Last**, `COMPLETE` uses completion/2 to
bind the plan digest, manifest hash, and every output name/hash. Partial groups have no receipt
and must never be adopted as complete results. Existing targets and originals are never replaced;
incomplete directories may remain after failure. Filesystem/race and fidelity limitations above
continue to apply.

CLI Apply accepts repeated `--input`: exactly one for plan/1–2, and exactly the plan's ordered
input count for plan/3. A separate schema-discriminated CLI adapter dispatches plan/3; its JSON
success summary lists `output_files`, while plan/1–2 retain `output_sha256`.

## Deskew as a planned, verified, lossless vector transformation (#12b)

Deskew execution follows the S1c.4 contract: detection is #12a and
produces observations; only an explicit plan changes output pages. A `layout/2` reference
such as `1:3@180~-1.25+copy` carries a signed deskew angle in **clockwise degrees as the page
is displayed**; `layout/1`, `plan/3`, and `manifest/3` keep working unchanged, and a `layout/2`
composes to `plan/4` without fitting or `plan/5` or `plan/6` with fitting (see below).
Zero angles are allowed and behave like plan/3.

Rendering, `RasterGeometry.crop_box`, and the deskew geometry use the visible region, the
CropBox intersected with the MediaBox, as viewers display it (#19); a CropBox inside the
MediaBox is unchanged. PDFium renders a matrix-wrapped image XObject up to about 1.6 px from
its mapped position at 150 DPI (rotation-dependent, largest at `/Rotate` 180); the mapped-share
gate samples source pixels at their centers so that this renderer offset is not compounded by a
sampling bias, and all four rotations with inside, outside, and partial CropBoxes pass (2026-10-30).
That offset was measured on small pages. On full-page scans the renderer's error grows across
the page (#207): PDFium draws a rotated image by sampling each device pixel through a
device-to-image matrix rounded to multiples of 1/256 (`CFX_BilinearMatrix` in
`cfx_imagetransformer.cpp`), so ink drifts up to about (width + height) / 512 device pixels
from its mapped position, independent of the scan resolution and the same in points at any
render DPI; vector content does not drift. A deskewed A4 scan drifted up to 5.5 px at 150 DPI
at angles up to 2 degrees and failed the former fixed 2-pixel neighborhood. The neighborhood
is therefore `deskew.verify_neighborhood_px`, see below.
`deskew.py` defines the geometry: the wrapper matrix is a rotation about the center of the
page's CropBox in unrotated user space, positive degrees meaning clockwise on display.
Because the `/Rotate` display rotation shares the CropBox center, the two rotations commute,
so one matrix produces the same visual correction for all four `/Rotate` values (the tests
prove this by rendered comparison, not assumption). Apply wraps each deskewed occurrence as
`[P, original streams..., S]` with `P = "q a b c d e f cm\n"` (six components with six decimal
places) and `S = "Q\n"`; the original streams stay byte-identical and no raster artifact is
produced. The matrix coefficients are quantized to the six written decimals inside
`deskew_matrix`, once, so the applied rotation, the truncation check, the provenance, the
fresh verification, and the text-layer quads all use exactly the written matrix — the
translation error of a full-precision matrix against its rounded wrapper would grow with
the CropBox origin magnitude. `manifest/4` records the angle, the matrix, and the SHA-256
of P and S per occurrence, so every location stays traceable to the source page.

Compose validates each deskewed occurrence in an isolated `deskew_check` worker. Before
classification or fitting, a nonzero deskew occurrence rejects any nonempty or malformed
`/Annots` with reason `annotations`; only an absent key or an empty array passes. This is
subtype-independent (URI links, notes, unknown subtypes, and others): deskew transforms only
page streams, not annotation rectangles or appearances, so preserving an annotation unchanged
would detach its hit area from its visible marker. The earlier form-widget restriction remains.
Because qpdf's page normalization removes non-array `/Annots`, the worker also walks the raw
page tree before normalization for inputs with deskewed occurrences, binding evidence by leaf
position in document order (including direct, typeless, and shared pages); cycles, bounds,
non-dictionary nodes, or a normalized page-count mismatch reject every page of that input.
Non-deskewed occurrences keep the existing annotation policy. The page
class must be `scanned` or `hybrid` (#11a classification), the original program must be balanced
(the #11b check), and no ink may leave the CropBox. The truncation check renders the page in
RGB at a fixed 150 DPI and finds foreground with a conservative paper-relative test, so
light and colored content counts like dark ink: the paper level is the 95th percentile of
the rendered luminance, and a pixel is foreground when it is at least 60 gray levels darker
than that level (a light-gray margin note) or its channel spread max(R,G,B) − min(R,G,B)
reaches 40 (a colored stamp). A page whose estimated paper level is darker than 200 has no
clear paper; its deskew is rejected with the `uncertain_paper` reason instead of being
judged on an unreliable foreground. For each raster row, the check maps the four outer
corners of the rectangle spanning the first through the last foreground pixel. The expanded
CropBox is convex. If all four corners lie inside it, so does every pixel center that fresh
verification samples in that row. A 2 pt tolerance covers raster quantization (one pixel
is 0.48 pt). The check reports the worst margin per page. A rejection names the page
reference and the reason.

Apply re-runs the same check against the exact staged inputs. Fresh `deskew_verify` also
independently rejects an annotated source page with `OUTPUT_INVALID`, including malformed
`/Annots` observed before normalization; it does not rely on check having run. Then the
ordinary inventory comparison expects the wrapped page digest for deskewed occurrences
(P, original streams, S, then the canonical MediaBox), and a separate `deskew_verify` worker
proves exact P and S bytes, that the streams between them hash with the MediaBox to the
source page digest, that everything else that determines the rendered page matches the
source page, and a spatial rendering comparison at a fixed 150 DPI. The page binding
fingerprints the page dictionaries (all boxes, the `/Resources` graph including image
XObject streams, annotations, and every other key) with exactly the deskew wrapper change
of `/Contents` allowed, compares `/Rotate` by its effective value, and resolves the
inheritable attributes (`/MediaBox`, `/CropBox`, `/Resources`) through both page-tree
chains — so a derivative with a tightened CropBox or a whitened image XObject fails even
with unchanged streams. The spatial comparison maps every source foreground pixel, from its
center, through the matrix into the derivative pixel that contains it: a mapped position beyond the 2 pt tolerance outside the CropBox fails outright,
and of the positions at least 2 pt inside, at least 99% must find derivative foreground
within a Chebyshev neighborhood of 2 pixels (one pixel is 0.48 pt) plus the renderer's
placement bound `ceil((|cos| + |sin|) * (width + height) / 512)` of the derivative raster
(#207): 4 pixels on a small test page, 8 pixels (3.8 pt) on A4 and 14 on A2 at small angles.
Measured drift stayed at least 2.1 pixels inside that radius for A5 to A2, angles up to 10
degrees, all four `/Rotate` values, and the 0.98 fit scale. At 2.2 degrees on A4 the radius
is 9 pixels. [Render tests](../tests/test_deskew_render_drift.py) at scales 0.95 and 0.90
check both intact and missing ink with that same radius. The wider radius costs local hole
sensitivity: a lost area narrower than about twice the radius is not seen by the
neighborhood, and only the 99% share bounds smaller losses; the band within 2 pt of the
edge is neither required nor counted, because rendering clips it on both sides (#136,
0.1.0a15: requiring it rejected fitted pages whose scan border touches the edge) — a whitened or clipped note leaves a local
hole that a global ink-count share could not see; for a fitted page the same comparison runs
with the scaled written matrix. The derivative's foreground bounding box
must also stay inside the CropBox. Non-deskewed occurrences keep today's verification. The
ADR 0002 raster budget bounds all rendering; a batch whose deskewed pages exceed it fails
closed. Journal/1, status, and the CLI discriminator accept `plan/4` additively.

### Fit instead of reject (#71)

Scanned pages carry foreground up to the sheet edge (scanner shadow, edge lines, full-bleed
content), so a pure rotation rarely stays within the 2 pt tolerance. Owner decision
2026-10-27: compose fits. `deskew_matrix(degrees, crop_box, scale=1.0)` is the rotation times
a uniform scale about the CropBox center, quantized once like before (scale 1 reproduces the
plan/4 matrix byte for byte). In the `deskew_check` worker, compose requests the fit
(`fit_scale`): per deskewed occurrence it takes the same outer corners as the
truncation check, computes the closed-form largest scale at which every point stays within
`CROP_TOLERANCE_PT` of the CropBox (each CropBox edge bounds the scale linearly), rounds it
**down** to four decimals, and re-checks with the exact written matrix, stepping down one
quantum if the six-decimal coefficient rounding made it miss. If the CropBox extends beyond
the MediaBox, the worker checks each candidate against the visible intersection while
keeping the declared CropBox center as the pivot.

Since 0.2.0a3 (#49), `create_batch_plan` validates `min_fit_scale` before starting a worker
and passes it to `deskew_check`. The default 0.95 allows a 5 % reduction. The hard range is
[0.90, 1] with at most four decimals. A floor of 1 permits pure rotation only. Both searches
keep scale 1 whenever possible and report `truncation` with the overshoot at the configured
floor if no allowed scale fits. The page size, boxes and original streams stay untouched.
The single lossless `cm` wrapper adds no clipping and enlarges no box.

The smallest actual scale selects the schema pair. With no reduction the pair remains
`plan/4` and `manifest/4`. Scales in [0.98, 1) use `plan/5` and `manifest/5`. Any scale
below 0.98 selects `plan/6` and `manifest/6` for the entire batch. Both fitted schemas bind
`deskew_scale` on every occurrence (default 1, below 1 only with nonzero `deskew_degrees`)
and record `scale` on each deskewed manifest page. The caller's floor stays out of the
artifacts, preserving existing digests. Newly written manifests still identify the actual
package version and hash the output PDF, whose document ID can vary between runs.

Changing a scale invalidates the plan digest. Apply (`deskew_check` without `fit_scale`)
checks the bound scale against the source, and `deskew_verify` independently verifies the
wrapper and the mapped foreground. A client can recompute the digest with a smaller scale.
Apply accepts it only within the schema bounds and after the same losslessness checks.
The choice of the largest fitting scale belongs to Compose.
Provenance checks the record's `scale` against the plan occurrence and reproduces the matrix
with it. `plan_io`, status, journal, the CLI discriminator, and textlayer planning
support both fitted schema pairs. The text-layer pages keep the `textlayer-plan/4` record shape
(angle, matrix, P/S hashes); the matrix already contains the scale, and the run binding
covers the full manifest record.

Compose collects all rejected pages: `DeskewRejectedError(CaptureError)` carries
`rejected: tuple[RejectedDeskew, ...]` with the layout reference, the 1-based output and page
index, and the reason code (`page_class`, `unbalanced`, `uncertain_paper`, `truncation`,
`annotations`). This adds a rejection reason without changing the exception shape, CLI exit
codes, or deskew mapping. Per-occurrence fallback removes only the rejected
occurrences' `~DEG` suffixes before recomposing, retaining rotation and copy markers. The
message names the first rejected page with today's wording plus the count of further ones and
contains no file paths, so the CLI output stays readable and a caller can drop the deskew on
exactly the listed pages. Other errors stay plain `CaptureError`.

`iceshelf-capture textlayer` accepts plan/4–6 runs. A run whose manifest carries any deskew record
plans as the additive `textlayer-plan/4` (pages carry their deskew record), and textlayer-
plan/2 and /3 stay byte-identical to their pre-deskew serialization so historical
artifacts keep their digests. Planning maps each OCR quad through the deskew matrix in
`page-points/1` before writing and before placement verification, so the invisible text
lands on the deskewed ink; the middle-streams rule already compares with the run output
page, whose digest covers the wrapper. Apply publishes the matching `textlayer-manifest/4`.
Before mapping any quad, planning validates the manifest's deskew provenance: the angle
must match the plan occurrence, and a fresh `deskew_provenance` worker checks the run
output pages themselves — the exact wrapper streams must hash to the record's P/S
SHA-256, and the effective CropBox with the record's angle must reproduce the recorded
matrix and its written wrapper. `iceshelf-capture propose` turns confident `skew` observations into `~DEG` suffixes on
retained raster occurrences (`deskew_proposals.py`); separator exclusions keep the bare
`K:P` reference. Observed angles are quantized deliberately to the two decimals the
layout suffix carries (round half-even on the binary double) and validated against a
documented 0.3° minimum worth correcting and the layout/2 cap of 10° (until #12a's profile
`geometry` section supplies `max_skew_degrees`), with usable observations agreeing within
0.2°. A measured angle with a review, or conflicting skew evidence, on a raster page
produces no suffix plus a located, **blocking** review item (`uncertain_skew`), never a
silent change; evidence without any angle only adds a notice (#88); `layout/2` is emitted exactly when a retained occurrence carries a deskew.

## Run journal and resume (S1b.3)

Evidence rules shared by `iceshelf-capture status` and `--resume`:

- Journal records may only name artifacts pinned in `started.artifacts`; anything else makes the
  journal inconsistent.
- A short journal write is rolled back to the last complete record.
- `complete` requires plan, receipt, and manifest to belong to the same family (organization
  or text-layer), the manifest schema to pair with the bound plan schema, and its
  plan-derived provenance to agree: ordered sources, outputs, occurrences, output page numbers,
  rotation deltas, copy markers, and exclusions (including reasons). For plan/3–6, batch
  `input_id` is also compared on pages and exclusions. For plan/4–6 it also
  requires deskew angles, and for plan/5–6 fit scales; unskewed occurrences have no deskew
  record. Observed rotations, source page numbers, deskew matrices, and P/S hashes are not
  re-derived by status. Disagreement blocks with `complete_invalid`, including pre-journal
  runs. Text-layer runs retain their separate metadata comparison.
- With a journal, `complete` additionally requires journal evidence for every completed
  artifact: each output, plan.json, and manifest.json, either published or staged with the
  same hash.
- A run without a journal (from before journal/1) is `complete` only through its verified
  COMPLETE receipt, because COMPLETE is the success boundary. Such a run can never be resumed.

Apply for plan/1, plan/2, and plan/3 now writes `.spcap/journal.jsonl` (`journal/1`).
[Recovery](recovery.md) describes the recovery boundary.
The journal models, append/read semantics, and nonblocking `fcntl.flock` remain unchanged.
`resume.py` supplies orchestration and journaled staging; `write_new_json` retains its existing
behavior for callers outside Apply. Every artifact uses a predictable `<name>.tmp` file,
opened exclusively, fully written and fsynced before its `staged` record. A same-directory
exclusive hardlink publishes it; the output directory is fsynced before the `published`
record and again after unlinking the temporary file. Every journal
append is fsynced. `staged.name` identifies the final artifact; its temporary name is derived.

All existing input, plan, limit, and batch request-size checks still precede fresh directory
creation. Inventory workers now return optional engine metadata alongside their page digests
(an additive worker/1 field; inventory/1 stays unchanged). Apply requires that metadata and
records the worker-reported pikepdf/qpdf versions, package version, and isolation mode in
`started` **after inventory and before transformation**. No native engine lookup runs in the
parent. `started` binds the plan schema/digest and the input SHA-256 values in order. The
unreleased journal/1 contract also requires a `limits` dictionary from `WorkerLimits`
(`dataclasses.asdict`), plus batch limits for plan/3. Resume pins the package version (key `smartpaper_capture`), pikepdf,
qpdf, isolation mode, and limits. Any upgrade or change blocks resuming an interrupted run;
start a new run instead.

A fresh run reserves the directory exclusively, then holds the writer lock throughout execution.
A resumed run rejects a symlinked output-directory root before taking the lock. It takes
that lock before journal reading and inventory, so a second writer fails fast. Only when the
lock file is missing does it first read the run and refuse one that `status` calls `blocked`,
because taking the lock would create the file. `apply_plan(..., resume=True)`, `apply_batch_plan(..., resume=True)`, or
`iceshelf-capture apply ... --resume` explicitly opts into reuse. Without it an existing directory is
still rejected. Resume preflight rejects missing/invalid journals,
completion evidence, changed schema/digest/ordered sources, engine/isolation/limits mismatch,
missing/changed published files, unexplained output files, and the entries inside `.spcap/` that
block a run for `status`: an unknown entry or blob, a run directory, journal, or blob without the needed permission, a symlink, an
invalid artifact index, or a lock that is not a regular file (#56, `RUN_BLOCKED`). No results, journal entries,
or leftovers are changed by these blocked cases. `.spcap/` is reserved control state;
only regular non-symlink `<artifact>.tmp` files for expected artifact names are allowed leftovers.
They are removed after preflight and verification of published PDFs succeeds, even without a
staged record (a crash can precede that record). Published `plan.json`, `features.json`, and
`manifest.json` are compared with their expected contents before that cleanup as well, so a
rejected resume leaves the directory, including a torn tail and leftovers, unchanged (#7). Apply creates no `.spdf-*` files here, so those
are unexpected. A linked-but-unrecorded artifact is adopted only if its staged hash matches.
A torn final journal line is ignored by readers and truncated/fsynced during cleanup before
any new append, after all read-only checks have passed. Cleanup rejects a journal with more than
one hard link on its open descriptor before truncation, adoption, or leftover removal; each journal
append also checks its own write descriptor before writing or rolling back. Status remains
read-only and may report such a run as resumable.
Power-loss durability and hostile same-UID filesystem races remain outside the guarantee.

Published PDFs are hash-checked and verified again in fresh isolated workers against the current
input snapshots: page count, rotations, and the existing decoded-content/MediaBox page digests.
This extends content verification to plan/1–2 as well as plan/3; its resource/reference fidelity
limitations still apply. A mismatch raises `OUTPUT_INVALID`. Verified published PDFs are kept
without relinking. Unpublished outputs are regenerated, staged, and published exclusively.
For a partial batch, the existing group transform may regenerate scratch copies of retained
outputs; those scratch copies are discarded in favor of the verified published bytes before
normal group verification. If all PDFs are published, no transform runs.

Fresh journal sequences (S = staged, P = published) are:

- plan/1 and plan/2: `started`, S(result.pdf), P(result.pdf), S(plan.json), P(plan.json),
  S(features.json), P(features.json), S(manifest.json), P(manifest.json), S(COMPLETE),
  P(COMPLETE), `complete`.
- plan/3–6: `started`, S(result-1.pdf) … S(result-N.pdf), P(result-1.pdf) … P(result-N.pdf),
  S(plan.json), P(plan.json), S(features.json), P(features.json), S(manifest.json),
  P(manifest.json), S(COMPLETE), P(COMPLETE), `complete`.
- Text-layer runs: `started`, S(searchable-N.pdf) for every output that gets a derivative, then
  P(searchable-N.pdf) for each of them, S(plan.json), P(plan.json), S(manifest.json),
  P(manifest.json), S(COMPLETE), P(COMPLETE), `complete`. They publish no `features.json`.

Resume appends no second `started` and no second publication for any artifact. It can repeat
`staged` for an artifact whose publication never happened. The final manifest and receipt use
exactly the fresh-run serialization and provenance. Regenerated PDF bytes may differ (for example
PDF document IDs); only their output hashes and the dependent manifest/receipt hashes may then
differ. Already-published PDFs and JSON files retain their exact bytes and inodes. The journal
itself naturally differs because it retains interruption/re-staging evidence.

`COMPLETE` is the last result file and remains the only success boundary. After its publication,
resume is blocked even if SIGKILL prevented the final `complete` journal record. The test-only
`resume._ALLOW_FAULT_POINTS` flag defaults to false; only a launcher under `tests/` enables it.
Together with `ICESHELF_CAPTURE_FAULT_POINT` it authorizes parent SIGKILL at `after-started`,
`after-staged-<name>`, `after-published-<name>`, and `before-complete`. Production never enables
that flag. The terminal `after-published-COMPLETE` case checks valid completion plus blocked
resume, rather than attempting to resume an already successful run.

Status requires plan.json and validates plans, manifests, and receipts using schema-version
discriminators. The recomputed plan digest must match the receipt. PDF hashing is bounded by
`WorkerLimits.file_size_bytes`; JSON reads are capped at 8 MiB. Unexpected entries block even
with valid COMPLETE. Apply leftovers are allowed only when the journal has not recorded
completion, covering the receipt-publication crash window; after recorded completion they
block. All control files and artifact blobs must be regular non-symlink files, opened for
read without blocking on FIFOs. OS failures return fixed status reasons without exception text.
Artifact-store writers must hold the run writer lock for `put` and append. Regular `.blob-*`
orphans are harmless to status and removed at the start of `put`. Index appends reject a
multiply linked index with `CaptureError` before changing it; recognition may already have written
a blob. Appends use one write, roll back on failure, and readers ignore only a torn final line,
not invalid complete records. An unaliased torn tail is discarded before the next append.

## Native process boundary (S2a / ADR 0002)

The parent never imports pikepdf. Every open/parse, inventory, transformation, and structural
verification runs in a separate `python -I -B -m iceshelf_capture._worker` process. Apply
snapshots the original once, obtains an inventory, validates the plan in the parent, transforms
in a second child, and verifies the output bytes in a **fresh third child**. The parent compares
output page count and rotations before exclusive publication; only the parent writes manifests
and `COMPLETE`. Engine metadata includes worker-reported pikepdf/qpdf versions and `isolation`.

`worker/1` uses frozen, strict, extra-forbidden Pydantic requests and responses. Operations are
`inventory`, `transform`, and `verify`; transform carries the plan and expected source inventory.
Success carries an inventory or engine versions; failure carries a stable isolation code and
only an allowlisted, fixed application validation detail. Stderr and exception strings never
cross into public worker errors. Unknown fields, invalid JSON, trailing data, wrong result types,
and pipe overflow are rejected. Test faults require both an explicit runner authorization and
a child-only environment flag, never set by application/CLI paths. The `readiness` operation
(#25) opens fixed synthetic bytes staged like any input and is dispatched before the shared
native imports, so the worker reports each engine it loads, the confinement it observes, and
the language data it finds as one probe; `check_readiness` always runs it strict.

Strict mode (the production default) probes prerequisites and wraps the interpreter with
`isolation_linux.sandbox_command`: read-only input at `/job/input.pdf`, one precreated writable
output at `/job/output.pdf`, read-only runtime paths, namespaces and seccomp. No automatic
fallback is allowed. The worker sets rlimits first, then installs the strict seccomp filter,
then imports pikepdf/native helpers. `--isolation limits-only` omits namespaces/seccomp and is
**for trusted local input only**, warns on stderr, and records weaker assurance in the manifest.
The sandbox (`isolation_linux.py`) uses bubblewrap with new user, network, mount, PID, IPC,
UTS, and cgroup namespaces, `--disable-userns`, `--cap-drop ALL`, a cleared environment, a
read-only root with only `/usr`, the interpreter, site-packages, and the package bound.
Parents of bound paths (including `/tmp`) may exist as initially empty synthetic read-only
directories, populated only to reach binds; host contents outside the binds remain invisible
and unwritable. There is a private `/dev`
that is also remounted read-only (device nodes stay usable, but no
ordinary files can be created there, #103), and per-file binds under `/job`. `probe()` verifies an empty effective capability set,
an active user namespace, and that a host sentinel is invisible. It also compares the
[required Python module locations](compatibility.md#python-installation-for-strict-workers)
in the caller and the isolated interpreter before starting a document job. The seccomp filter
(`seccomp_linux.py`) denies with EPERM socket, process/thread creation, exec, ptrace,
namespace/mount (including the new mount API), io_uring, pidfd, bpf, keyctl, and module
syscalls, kills on a foreign architecture, and fails closed, also when libseccomp cannot
resolve a denied name. The one exception is `open_tree_attr`, which is newer than many
libseccomp releases: it is then denied by its number. Ubuntu 24.04+ hosts need an AppArmor
profile granting `userns` to `/usr/bin/bwrap` (ADR 0002). Residual risks: the policy is
a denylist; a same-UID host process racing the bind of a symlinked staging file is out of scope;
output verification runs in a fresh worker but cannot prove content fidelity.
In containers, the outer boundary is a seccomp profile that adds only bubblewrap's recorded
namespace calls to Docker's default, plus the `iceshelf-capture-worker` AppArmor profile, which production
requires on AppArmor hosts; settings, evidence, and the residual risk are in
[deployment isolation](deployment-isolation.md).

The parent stages files in a private mode-0700 temporary directory and cleans it whenever it
leaves through its context managers. The CLI turns `SIGTERM` into such an exit (code 143); a host
that embeds the library handles `SIGTERM` itself. `SIGKILL` leaves the directory behind. The parent
launches without shell or preexec_fn, closes inherited descriptors, starts a process group,
and passes only `LANG`, `PYTHONDONTWRITEBYTECODE`, and a system-only `PATH`. Nonblocking pipes
bound memory use. Timeout/overflow kills the entire process group and reaps the child.

Initial defaults: CPU 30 s soft / 31 s hard; wall 60 s per child / 180 s per Apply; address space
1 GiB (`RLIMIT_AS`, not RSS); file size 256 MiB; 64 open files; core dumps disabled. Request and
response caps are 8 MiB each (the group response includes page digests); stderr cap is 16 KiB.
The request cap covers maximum-count batch plans with 500-character ASCII exclusion reasons
and inventories; Unicode or JSON escaping can exceed it and is rejected in parent preflight.
CLI Apply reads plan files with an 8 MiB bound. Input limits remain 128 MiB / 1,000 pages.
The parent snapshots an input only from a regular file: it opens the path read-only and
nonblocking, validates the held descriptor with `fstat`, and only then performs the bounded read,
so a directory or device, like a FIFO, raises a prompt `CaptureError` instead of blocking outside
the worker. The read loops over `os.read` until EOF or until the 128 MiB bound is exceeded, so
short reads cannot deliver a truncated earlier revision or evade the size check. Errors from the
open itself, such as a missing file or a permission failure, remain ordinary OS errors. Symlinks
are followed: a link to a regular file is accepted, and a link to a FIFO is rejected by the same
descriptor check (#165).
Apply checks the overall deadline between phases and before publication of `COMPLETE`; ordinary
synchronous filesystem operations themselves are not interruptible by this supervisor.

Stable worker error codes: `ISOLATION_UNAVAILABLE`, `INPUT_REJECTED`, `WORKER_TIMEOUT`,
`RESOURCE_LIMIT`, `WORKER_CRASH`, `WORKER_PROTOCOL`, `OUTPUT_INVALID`, and `OCR_UNAVAILABLE`
(missing language data or glyphless font, or an engine that does not start). CPU/file-size signals
and reported allocation failures map to `RESOURCE_LIMIT`; other signals map to `WORKER_CRASH`.
Under strict isolation bubblewrap exits with 128 + signal instead of passing the signal on, and
the parent translates that status back before it applies the same mapping (#57).
An exception that the worker catches without a classification is also `WORKER_CRASH`. Its
response then carries the additive worker/1 field `failure` (`internal_error`, or `os_error` for
an operating-system error other than the file-size limit), which reaches the caller as the error
context `worker` (#187). A worker that died cannot set it, so the context separates an internal
error such as #185 from an abnormal exit. Only this fixed value crosses the boundary, no text.
An `OUTPUT_INVALID` response carries the additive worker/1 field `check`, one value of the fixed
output-check vocabulary (`OUTPUT_CHECKS`), which reaches the caller as the error context `check`
(#207). The field is required for `OUTPUT_INVALID` and refused for every other code; a value
outside the vocabulary is `WORKER_PROTOCOL`, because parent and worker ship in one package. The
parent-side output checks raise the same values, so a check names the same verification wherever
it ran ([consumer contract](consumer-contract.md#output-checks)).
Known limitation (#97): a native qpdf allocation failure while decoding a stream reaches the
worker as pikepdf's `DataDecodingError`, the same type as a damaged stream, with no reliable
non-textual signal, so it is reported as `INPUT_REJECTED`; the message text is not trusted for
classification.
A success response followed by nonzero exit is never success. Errors leave no `COMPLETE`.
Parent-side plan validation and publication errors remain `CaptureError`/`OSError` by type.
Since 0.1.0a20 they carry codes of the `error/1` catalogue such as `PLAN_INVALID`, `PLAN_STALE`,
and `OUTPUT_EXISTS` (#187). There is no `PUBLICATION_FAILED` code: publication into a host's
store is a host step.

## OCR observations and reuse (#11a)

`recognition-profile/1` now accepts an optional `ocr` section (alone or with codes/zones):
`languages` is a unique tuple of 1–4 tessdata names matching `[a-z][a-z0-9_]{1,31}`;
`pages` is `scanned` (default), `scanned_and_hybrid`, or `all`; `min_confidence` defaults to
0.6. An explicit `source: "ocr"` zone requires OCR rules. Existing `text_layer` zones are
unchanged: missing text still yields the existing review reason, never implicit OCR.

Only workers load `libtesseract.so.5`, after setting `OMP_THREAD_LIMIT=1`. Our C API binding
uses explicit distribution tessdata paths, grayscale pixels, source DPI, PSM 3 (automatic,
without OSD) for pages and PSM 6 (single block) for zone bounding-rectangle crops. It frees
iterator text, iterators and engine handles. One engine is initialized per job and reused
for page OCR and every OCR zone; each read sets its own segmentation mode. No subprocess or
network is used; sandbox and
seccomp remain unchanged. The fixed directory list is `/usr/share/tessdata`,
`/usr/share/tesseract-ocr/5/tessdata`, `/usr/share/tesseract-ocr/4.00/tessdata`. All requested
languages must exist together in one directory; missing data is an explicit input error.
Engine provenance records Tesseract's version, `languages` joined with `+`, and one SHA-256
parameter keyed by each requested language. With geometry orientation enabled, OCR provenance
also includes the OSD model hash; otherwise no OSD data is loaded. Native dependencies and
redistribution considerations are in the [license inventory](native-licenses.md).

The unreleased `observation/1` adds the strict `text_source` kind and a required `text_source`
object only on that kind: `page_class`, `character_count`, `image_coverage`, `decision`,
`status`. PDFium measures the text layer's character count and image-object bounds recursively
(entering up to 16 forms), clipped to the unrotated visible region, the CropBox intersected
with the MediaBox (#19). A deterministic Form XObject
probe shows PDFium folds the immediate Form /Matrix into child objects: one form gives
page-space bounds, but nested forms can leave image bounds in form space. The reader maps
bounds through every containing form object's matrix before page clipping.
At most 4,096 image objects enter the quadratic union calculation; further images produce
a review reason and conservative coverage 1.0 (favoring OCR rather than skipping it).
Coverage is their union area divided by
the visible area, not a sum that double-counts overlaps; a page whose CropBox does not
intersect its MediaBox is rejected. For transformed images these are
axis-aligned bounds, not pixel-mask coverage. A nonzero character count is a text layer:
with coverage below 0.5 it is `native`, otherwise `hybrid`. Without characters it is `empty`
below 0.5, otherwise `scanned`. These measurements do not attest text correctness or visibility.

Each examined OCR-profile page has exactly one `text_source`. Its decision is `ocr` for the
profile-selected classes, otherwise `text_layer` (including empty pages). Status is `complete`
when selected OCR finished, `not_required` when page OCR was not selected, or `incomplete`
only when the parent's per-page time/resource recovery fails. On an unrecoverable
time/resource failure the three measurement fields are explicitly null: classification is
unknown, not invented. Page overflow remains a review reason on a complete source, retaining
lines before the bound. Zone overflow and an out-of-raster zone remain review reasons only
on that zone observation; they never change page completeness. `ocr_text` contains line text, the
clockwise polygon converted through `page-points/1`, raster geometry, engine provenance, and
Tesseract's mean word confidence divided by 100. Confidence is not a correctness probability;
values below the profile threshold carry a review reason. OCR is **not guaranteed verbatim**.

Bounds are 256 lines/page, 4,096 characters/line, 65,536 characters/page; overflow is reviewed
but complete, never silently accepted. The text-layer plan and manifest name such a page with
`ocr_truncated`. Zone text joins whole bounded lines with newlines and is
also capped at 65,536 characters, with visible overflow. OCR jobs contain at most two pages
(estimated ten seconds/page, targeting twenty seconds below the 30-second CPU and 60-second
wall limits), as well as the existing pixel bound. This is a conservative scheduling heuristic,
not a time guarantee. Time/resource failures retry every page separately; a still-failing page
returns an incomplete observation while successful pages survive. Other worker failures abort.

`iceshelf-capture recognize ... --store DIR` optionally holds the S1b.3 writer lock and reuses completed
per-page observation sets. The `ArtifactKey` uses source SHA-256, page, operation
`recognize-ocr/1`, Tesseract version, and a canonical digest of the complete profile digest,
engine provenance (including every language-data hash and the enabled OSD hash), the renderer
build (PDFium version, feature flags, and origin; since 0.1.0a21, #195), the version of the
code reader (zxing-cpp) when the profile reads codes, and implementation
revision `ocr-geometry/6` (`/3` invalidated pre-review skew and zone OCR results; `/4`
invalidated zone text read before every registered polygon was masked, #105, and text-source
classes measured against the raw instead of the visible CropBox area, #19; `/5` invalidates
entries that did not name their code reader, #74; `/6` invalidates skew angles that no second
measurement had confirmed, #88). One bounded
`ocr_info` worker reports both engines without doing OCR, so the parent imports no native
library for the key. A result is reused only under the renderer build that produced it;
another PDFium version, flag set, or origin is a miss, not an error. The same holds for the code
reader, whose version is also compared with the cached code observations. Entries written before
the renderer or the reader was bound miss as well and stay in the store. Inventory and metadata still run on
cache hits. Missing/incomplete pages alone are recomputed. Blob
hashes and page/profile/engine bindings and profile-producible observation shapes are checked
before adoption; invalid cached observation entries are misses and get recomputed. A damaged blob
is never overwritten: its page is recomputed on every run and stays uncached until an operator
removes the blob. The store
is operator-local state: its directory (including existing control/artifact directories) must
be owned by the current user and not group/world-writable. Reused observations are re-validated
for binding and shape, but their OCR text is not re-derived. Hashes are not authentication;
a malicious same-user writer is outside this trust boundary. Low confidence is a
completed result needing review, so it may be reused. Without `--store` there is no persistent
cache. Store use requires an OCR profile. CLI summaries add complete, incomplete, and
not-required page counts alongside the observation review count. Observations do not constitute
a published PDF/manifest success set and never modify originals. The separate #11b step below
consumes those observations without running OCR again.

## Orientation and skew observations (#12a)

The optional `recognition-profile/1.geometry` section enables `orientation` and `skew`
(default true each), `min_orientation_confidence` (default 10.0, finite and nonnegative),
and `max_skew_degrees` (default 5.0, finite, >0 and ≤45). Geometry alone is valid when at
least one detector is enabled. Geometry jobs use the same two-page scheduling cap as OCR.
All calls stay in the existing isolated worker; no sandbox policy or system dependency changes.

OSD uses `TessBaseAPIDetectOrientationScript` on the raster **as displayed**, including the
source's effective `/Rotate`. An `orientation` observation records `orientation_degrees`
(the clockwise correction 0/90/180/270, not the input's orientation), raw
`orientation_confidence` (OSD margin, not a probability or the 0–1 OCR `confidence`),
raster geometry and Tesseract version/model provenance. The `osd` parameter is the SHA-256
of distribution `osd.traineddata`, found through the same fixed tessdata lookup. Failed OSD
has null degrees/confidence and review. A below-threshold candidate keeps its measured
fields as diagnostic evidence but **counts as unknown**: review, no raster turn, no rotation
proposal. Threshold equality passes. The calibrated default 10 separates sparse-sheet
controls (no result or margins 3.47–9.30) from 12 full-sheet trials (13.31–14.86), all correct
at 0/90/180/270 and ±2° skew. This synthetic calibration is not accuracy assurance on real
scans.

Confident orientation turns the OCR input via lossless Pillow transpose (CW 90 = Pillow
ROTATE_270; CW 180 = ROTATE_180; CW 270 = ROTATE_90). OCR line corners start in upright
TL/TR/BR/BL reading order, are inverse-turned with continuous raster-edge coordinates,
then pass through `pixel_to_point` with the **original** displayed raster geometry. For an
original W×H raster, upright (x,y) maps back to (y,H−x), (W−x,H−y), or (W−y,x) for
90/180/270. Vertex order is never sorted. `text_source.orientation_applied` records the
actual correction (default 0). Codes and anchor registration retain the displayed source raster.
OCR zones use the upright raster: registered source polygons are forward-turned before cropping,
masked to exclude ink outside a still-skewed polygon, and crop offsets/line corners are mapped
back like page OCR. The zone observation retains its registered source-page polygon. Profiles
should put OCR zones inside printed field borders rather than include those borders. PDFs and
originals are never turned here.

`TessBaseAPIAnalyseLayout` / `TessPageIteratorOrientation` analyze the upright raster.
`skew.skew_degrees` is **the clockwise correction as displayed** (negative Tesseract deskew
radians converted to degrees); positive means an input tilted counterclockwise. This sign is
unchanged across all four source `/Rotate` values after orientation normalization. The iterator
visits every text-line position (RIL_TEXTLINE = 2), skips positions without a text-line bounding
box, and weights each position's block angle by `max(1, line-box width × height)` in raster pixels.
The aggregate is the lower weighted median: sort angles ascending, then take the first whose
cumulative weight reaches half the total. This prevents a small level header from overriding a
larger tilted body; no text lines anywhere yields null. Unknown orientation or an angle beyond
the profile maximum causes review. Float rounding within 0.00001° of ±45° is clamped; clearly
out-of-range or nonfinite values become null with `Skew outside supported range [-45, 45]`
review rather than a child validation crash. A skew-only profile assumes the displayed
raster is already upright. No deskew is executed or proposed in #12a.

There is one OCR/layout handle per job, reused for all pages and zones, and a separate OSD
handle initialized with `osd` (different models/segmentation state). The script-name out-parameter
is an opaque `c_void_p`. **Runtime ownership exception:** the installed Tesseract 5.5.3 returns
an engine-owned script-table pointer; despite the `capi.h` instruction, calling `TessDeleteText`
on it causes a double free when closing the handle. It remains borrowed on this runtime; the
requested portable ownership resolution is open (see the session review evidence).
Geometry-only skew uses one `eng` layout handle; orientation-only uses just the OSD handle. Every handle is closed
on success or failure. OCR provenance and cache keys include the OSD hash when enabled, so
changing the orientation model invalidates OCR reuse. Parent shape checks on fresh/cache
results require exactly one enabled geometry kind per page, reject disabled kinds,
inconsistent review/threshold or applied-turn claims, and mismatched OCR/OSD provenance.
Per-page time/resource recovery returns reviewed, unknown geometry plus incomplete OCR;
incomplete results are not reused.

`iceshelf-capture propose` adds `rotate` actions with orientation evidence and `K:P@deg` references for
confident nonzero corrections on retained pages. A reviewed or low-confidence candidate of
90/180/270 blocks the layout as `uncertain_orientation`. Failed OSD (null) and reviewed or
low-confidence zero instead add an informational `uncertain_orientation` notice, retaining the
observation review and layout. Missing/duplicate evidence remains a blocking integrity finding.
Excluded separator pages never block for orientation. Zero corrections add no action.
Only compose/apply executes accepted rotations; `layout/1` and plan/3 are unchanged. The
orientation hook is isolated from separator logic and future deskew proposals.

### Comparing OCR readings when OSD is uncertain (#85)

OSD needs a lot of text. A receipt or a table of numbers often stays below its threshold
although a person, and OCR, can read the page. The optional `geometry.ocr_comparison` section
of the profile decides such a page by reading it. Without the section nothing changes; it
needs `orientation` and `ocr`.

The comparison runs only when the OSD result does not count as known (no result, or below
`min_orientation_confidence`) and only for a page that OCR reads anyway. A page with a certain
OSD result is read once, as before. The rule `ocr-comparison/1`:

1. Read the page as displayed. Count the characters that carry text (letters and digits) and
   weight the line confidence with them. Tesseract turns sideways text itself and reads it as
   confidently as upright text, so confidence alone cannot see a quarter turn. The line boxes
   can: characters in lines that are taller than wide count as *crosswise*. A box without an area
   does not count.
2. With fewer than `min_characters` in total, stop: undecided.
3. If most characters are crosswise, read the page at 90 and 270, else at 180.
4. The two directions of that axis compete; after a crosswise first reading, that reading itself
   does not. The one with the higher confidence wins if it has at least `min_characters` (default
   20), a confidence of at least `min_confidence` (default 0.6), a lead of at least `min_difference`
   (default 0.3) over the other direction, at most half as many crosswise as other characters, and
   if the other direction was read with at least half as many characters. Otherwise the page stays
   undecided. Confidences count with six decimals, so 0.7 leads 0.4 by exactly 0.3.
5. A reading that hit the OCR output bound (`truncated`) covers only a part of the page. With one
   such reading the page stays undecided.

A page whose page points cannot carry single pixels is not compared and stays uncertain, as
without the option. No real page is affected: at 300 dpi its MediaBox would have to reach more
than 2^46 points from the origin, or its visible region would have to be a tiny sliver.

A decided page is processed as if OSD had been certain: the raster is turned, the winning reading
becomes the page text without another pass, skew is measured, and for a correction other than 0
`propose` adds the `rotate` action with this evidence. An undecided page behaves as without the
option: `uncertain_orientation`, no turn. The raw OSD fields keep their measured values in every
case.

The orientation observation records the rule, the measurements of every reading, and the decision in
`orientation_comparison`. The parent process recomputes the decision from the measurements and the
profile, and rejects a comparison that is missing where it was due, present where OSD was certain,
or that does not match the applied turn. It also measures the reading of the applied turn again from
the page's OCR lines: their text, confidences, and corners on the upright raster must give exactly
the stored numbers. The other readings leave no lines behind, so their numbers are the worker's
word. These checks hold for worker answers, for cached results, and again when `propose` or a
text-layer plan takes up stored observations of a profile with this section; `propose` checks the
pages it keeps, not excluded separator sheets and blank pages. Observations of a page that the set
does not name are refused too. A successful worker answer never calls a page incomplete, and it
holds a comparison only if the request allowed one. A stored
incomplete page is taken up only as the parent records it: without lines, turn, or angle.

A page is read up to three times, so a job of such a profile holds one page instead of two. If it
exceeds its time or memory limit, the parent reads the page once more without the comparison. If
that attempt fails too, the page is incomplete, as without the option. If it succeeds, its text is
kept. Where a comparison would have been due, the orientation then stays uncertain with the review
text `OCR comparison stopped at the worker limits`, and the result is not cached; a page with a
certain OSD result or without OCR is complete and cached as usual.

These checks hold for every page with or without this section, in worker answers, cached results,
and stored observations (#89). A page is rendered once, so its orientation, skew, text source, and
OCR lines name the same raster, whose region lies inside the MediaBox and gives its size; only the
records of a page that the worker limits stopped name none, and they hold no measurement. The text
source names the turn that the orientation proves, or none when the orientation is unknown, and then
there is no skew angle either. The corners of every OCR line show the applied turn, because the text layer takes
their order as the writing direction; a raster whose page points cannot carry single pixels proves
nothing about this order.

Measured on synthetic pages at 300 dpi (Tesseract 5.3.4): a receipt or letter takes 0.3 to 1.2
seconds longer; a page full of 7-point text takes 13 seconds instead of 7, and 19 seconds when it
lies sideways.

The limits come from a synthetic calibration with 24 page kinds, upright and upside down. Pages
with readable text differ by 0.26 to 0.96, most of them by far more than the limit; pages that
read the same both ways by at most 0.15. No page was turned the wrong way. Limits of the rule:
it was not measured on real scans, handwriting, or photos. A script outside the profile
languages usually stays undecided. `corpus.eval_orientation` repeats the measurement on seven
page kinds in all four directions and fails on a single wrong turn.

Profiles without the section keep their digest, and observations without a comparison keep
their JSON; `orientation_comparison` is absent there.

### Confirming the skew with a second measurement (#88)

Tesseract's layout analysis measures dense text precisely, but it fails without saying so. On a page
that is turned too far, holds few lines, or carries scan noise it answers exactly 0.0, or it finds
no lines. How far it reaches depends on the direction of the turn. A second measurement therefore
runs on every page whose skew is measured, a projection profile (`native_skew.py`): the page is
reduced to 1.4 megapixels of ink on empty paper and turned from −12° to 12° in steps of 0.5°, then
0.1° around the best angle. Level text puts its ink into separate pixel rows, so the squared
differences between neighbouring rows are largest at the angle that levels the page. Two numbers
say how much this is worth:

- `distinctness`: the best row contrast as a multiple of the median over all angles. Text lines
  reach 6 to 80, a single word or a receipt 2 to 8, an empty page 0 to 2.
- `rival`: the strongest other peak, at least 2° away, as a share of the best one. A tilted stamp on
  a page with few lines, or the black border of a turned sheet, reaches 0.25 to 0.6.

The rule `skew-comparison/1` (`skew_comparison.py`) decides. A profile is *clear* when `rival` is
below 0.25 and the angle lies inside the searched range:

1. A layout angle beyond `max_skew_degrees` keeps its review and blocks the proposal as
   `uncertain_skew`, as before. A layout angle beyond the searched range that a higher maximum
   allows stands as well, because the profile cannot judge it.
2. Both angles agree within 0.3°: the layout angle counts, as before. An exact 0.0 of the layout
   analysis counts only with a clear profile of at least distinctness 3.
3. A clear profile of at least distinctness 5 counts alone. If the layout analysis measured an
   angle other than 0.0 within 1°, distinctness 3 is enough. An angle beyond the maximum that only
   the profile found is not recorded; its review is `Skew exceeds maximum degrees in the row profile
   only`.
4. Otherwise no angle is recorded, with the review `Skew not measured reliably`, or `No text lines
   for skew measurement` when the layout analysis found none.

An observation without an angle never blocks: `propose` leaves the page as it is, and adds a notice
when it keeps the page and its text source is `scanned` or `hybrid` without a review of its own (such
as `OCR output bound exceeded`). Every other page, and every page of a profile without `ocr`, gets
neither a correction nor a notice, as before.

The skew observation keeps both measurements in `skew_comparison`. The parent derives the angle and
the review from them again and rejects a worker answer or a cache entry that contradicts them or
lacks them. One answer has no measurement to check: when the layout analysis returns an angle
outside ±45° or a value that is not finite, the page is reviewed as `Skew outside supported range
[-45, 45]`. The parent takes this as stated, as before, because it can only withhold an angle and
never set one. `propose` and the text-layer plan reject a stored set that contradicts its
measurements or does not name their page, on every page, also one that the proposal excludes. A page
that the worker limits stopped has no angle and no measurement. Stored sets from before this field
stay valid.

`corpus.eval_skew` measures six page kinds, clean and with blur, noise, low contrast and JPEG
artifacts, turned by 0, 1, 2, 3, 4, 5, 7 and 10 degrees in both directions, at 200 dpi (Tesseract
5.3.4). **Pages with three or more full text lines are measured within 0.3° from −10° to 10°.**
Receipts, single words and sparse lines of digits are mostly measured when the scan is clean and are
often marked as not measured when it is noisy. No turned page was reported as level. The measurement
takes about 0.35 seconds per page. Limits: real scans were not measured. A page whose only content
is one tilted straight pattern, for example a stamp or a long diagonal line, gets the angle of this
pattern when it lies within `max_skew_degrees`.

Compatibility: these are additive extensions of **unreleased** recognition-profile/1,
observation/1 and proposal/1. The new defaulted geometry/text-source fields change canonical
model serialization and hashes; regenerate recognition/proposals and text-layer plans from
older development artifacts rather than editing hashes or reusing old interrupted runs.
No released schema is silently changed. `corpus.eval_orientation` reports OSD/skew calibration
and before/after upside-down OCR; `eval_ocr` now gates upside-down quality too, and
`eval_textlayer` requires its correctly placed `add` layer, plus content-turned 90/270 pages
with `/Rotate=0`. Independent quad-bounded extraction in observation reading order passes the
clean gates; raw full-page PDFium spatial order can reverse columns on clockwise content.

## AI document boundaries (#68)

Model-independent contract. A producer outside the core
(a model, local or behind Iceshelf's provider routing) writes a boundary set per input:
per source page a decision (`starts_document`, `continues`, `undecided`), a confidence, and
typed cues (kind, `this`/`previous` page, optional polygon) without free text, plus the producer
tuple (engine, engine version, provider, prompt revision). A decided record needs a confidence
and at least one cue. `boundary-set/1` stays valid for adjacent-only producers; its previous
page is the previous source page. `boundary-set/2` records the actual comparison page, which
may be earlier, and an explicit reason for every undecided record (`no_comparison`,
`blank_skipped`, `request_failed`, `invalid_answer`, `model_unsure`, `insert_conflict`, and for
combined evaluation sets `comparison_mismatch` and `members_disagree`). Such records have no
confidence or cues. Comparison pages must precede the current page in the same inventory;
cue polygons use `page-points/1` within the referenced page's MediaBox. Vision producers use
version 2: no page the model classified as an insert becomes the next comparison, and an insert
answer that contradicts the membership decision is undecided with `insert_conflict`.

`propose` uses boundary sets only together with a `boundary-policy/1`: `min_confidence` (owner
set, no default), the exact approved producer tuples, `release` (`review` or `automatic`), and
`separators` (`authoritative` or `review_conflicts`). Each input needs exactly one set; a foreign
source, unknown or repeated page, wrong order, or a producer not approved is a `CaptureError`.
A page without a record (separator pages included) is the review item
`missing_boundary_observations`. Separators keep priority: in an input with at least one
separator page the AI never adds a split, and contradicting confident evidence becomes a notice
(`authoritative`) or a review item (`review_conflicts`). In an input without separators a
confident `starts_document` splits, a confident `continues` stays, and anything else is
`uncertain_boundary`. With `release = review` every AI split also carries
`ai_split_requires_review`, so it never reaches the automatic release of ADR 0004.

A proposal made with a policy and only version 1 boundary sets is the unchanged `proposal/2`;
any version 2 boundary set selects `proposal/3` with the same shape. Both carry the policy and
per-input boundary hashes and the boundary record plus producer on AI split actions and boundary
findings. Version 2 records, including undecided reasons, travel only in `proposal/3`.
`load_proposal` reads all three schemas. Without a policy the output is the unchanged `proposal/1`.
Compatibility: `observation/1`, `proposal/1`, and
`recognition-profile/1` are released and unchanged; golden tests pin their JSON and hashes to
the previous release. `iceshelf-capture plan compose` reads only the layout and is unchanged.

Evaluation: producers and the scoring of boundary sets against labeled documents are
measurement tools outside the core; they are not part of this repository
([ADR 0006](decisions/0006-public-release-as-iceshelf-capture.md)).

## Blank pages in proposals (#145)

Owner decision of 2026-11-05: blank sheets leave the proposed layout through a fixed deterministic
rule. Nothing is sniffed or defaulted: the rule applies only when `propose` receives a
`blank-policy/1` and one `ink-set/1` per input (`iceshelf-capture ink`, then `iceshelf-capture propose --blank-policy
--ink`). Without both the output is unchanged; one without the other is a `CaptureError`. Released
`observation/1`, `recognition-profile/1`, `proposal/1`, and `proposal/2` do not change, because a
blank page reaches a proposal as an ordinary exclusion whose reason names both digests.

`ink-set/1` is numbers per page, no content: background, ink share, largest extent, text layer
characters, and annotations. The worker measures it (operation `page_ink`, `native_ink.py`); the
parent never parses a rendered page. Measurement `ink/1`: 100 dpi grayscale as displayed, 3 % of
each side cropped off, a 3x3 box filter, ink is every pixel more than 8 levels from the page
median in either direction, and the extent is the largest bounding-box side of any 8-connected
component, not traced above 1 % ink share. A new measurement needs a new value, so old evidence
never reads as new. Evidence with another source hash or other pages is rejected.

The set's `engine`, like the `zone-text` engine of text-layer zones, names PDFium by its numeric
version (`native_raster.pdfium_engine`, #185). pypdfium2 appends feature flags and a non-default
binary origin to its own version string (`159.0.8149.0@sourcebuild-toolchained` for the 5.15
wheels); here they are the engine parameters `flags` and `origin`. The default pdfium-binaries
build without flags has neither and keeps the identity it had before 0.1.0a20. The same PDFium
version from another origin is distinct evidence.

The rule is one-sided, because a kept blank page is harmless and a dropped page with content is
not. A page is blank only if it has no text layer and no annotation, its background reaches
`min_background`, its ink share and extent stay within the policy, and recognition found no code
and no value with a letter or digit. A page whose text recognition is incomplete, or where the
page, a line, or a zone carries a review reason, is kept: missing text is not evidence of a
blank page. An unknown orientation or skew
does not keep a page, because both are measured on text and every blank page reports them so.
Limits are in `corpus/profiles/blank-policy.json`, explicit in the policy with no defaults.

A blank page is excluded without touching the state around it: it does not end the document, the
separator state and pending evidence carry across it, and a model's decision on it is ignored. A
missing boundary record on it is still `missing_boundary_observations`. It does not count as a
start either: the first non-blank page is the input's start. An input or batch of blank pages only
ends in `no_document_pages`, which is review, not an empty layout. Excluded pages stay accounted for
in `plan/3` as usual, and the source is never changed. The threshold is calibrated on synthetic
pages only; real duplex backs are not measured yet.

## Searchable derivatives (#11b)

The binding text-layer contract is implemented separately from
ordinary Apply. Ordinary page-digest verification remains unchanged. Explicit CLI usage:

```bash
iceshelf-capture textlayer plan run --observations observations.json --profile ocr-profile.json \
  --output textlayer-plan.json
iceshelf-capture textlayer apply textlayer-plan.json --run run --observations observations.json \
  --output-dir searchable
# Only for an interrupted searchable directory:
iceshelf-capture textlayer apply textlayer-plan.json --run run --observations observations.json \
  --output-dir searchable --resume
```

Repeat `--observations` for additional sets and `--profile` for their producing profiles. The JSON summaries count every `add:ocr` and
`skip:<reason>` occurrence. No OCR quality or verbatim guarantee is added by making text searchable.

### New additive schemas and bindings

`models_textlayer.py` defines `textlayer-plan/3`, `textlayer-manifest/3`, and unchanged
`textlayer-completion/1`. Existing plan/1–3, manifest/1–3 and completion/1–2 keep their meaning.
Version 3 adds the graphics-state envelope/precondition and independent placement verification
below, retaining version 2's bound profile content and confidence evidence. Planning requires
`--profile`. Apply/resume accepts `/3` and `/4` (`textlayer-plan/4` is the deskew variant described
earlier): regenerate a plan and use a new directory for old `/1` or `/2` runs. Both legacy models
remain available for read-only status, not execution.
No existing artifact is rewritten. Journal/1 recognizes all three text-layer plan versions;
worker/1 adds `textlayer_font`, `textlayer_state`, `textlayer_text`, `textlayer_transform`, and
`textlayer_verify`.
Status understands completed and interrupted text-layer runs.

The plan digest uses the existing canonical JSON convention excluding `plan_digest`. `run`
binds the exact manifest and COMPLETE bytes and the ordered output names/hashes of a completed
plan/3 run. Planning checks completion/journal evidence, hashes the output snapshots, compares
manifest mappings with their composition plan, and inventories the run PDFs in workers. Each
observation binding includes the file hash, source hash, profile name/revision and profile hash.
Planning additionally requires the producing `recognition-profile/1` content. Its canonical
`profile_digest` (not the raw file hash), name and revision must match the observation set.
The validated profile is embedded as `profile_content` in each observation binding, covered by
the plan digest, and rechecked at Apply/resume. This makes the threshold independently available
without allowing an arbitrary profile or requiring a mutable profile file during execution.
Per-observation page/source/profile consistency and per-page uniqueness are mandatory: overlapping
sets, duplicate text sources, or OCR lines without a complete OCR source are errors. Missing
observations remain explicit skips; identical-byte input instances map through the same hash/page
observation, and explicit copies receive the same lines. Hashes bind content, not authorship:
self-consistent observations are operator-provided evidence, not independently re-recognized text.
Apply reconstructs and compares the entire plan before reserving any new output directory, so
edited plans, stale observations, changed runs and changed fonts fail before publication.

Each `outputs` entry records `source_file`, `source_sha256`, optional `derivative_file`, and
ordered `pages`. Each page has the source hash/page ID, copy flag, run MediaBox/rotation/digest,
decision/reason, lines, `line_count`, and nullable `stream_sha256`. Native/hybrid pages are skipped
even when OCR observations exist; incomplete/not-required/no-observation cases are also explicit.
A complete OCR result on scanned/empty pages is `add` only with nonempty lines and sufficient
character-weighted mean confidence: `sum(confidence * len(text)) / sum(len(text))` must be at
least that bound profile's OCR `min_confidence`. Equality passes; no pre-comparison rounding
or whitespace stripping is used. Otherwise eligible pages skip as `low_confidence` or, with
zero OCR lines, `no_text` (never an empty layer). A page is also skipped as a whole, because a
page with a missing line would look complete, when Apply could not finish it:

- `unverifiable_text`: a line does not survive the independent check of the derivative.
  `textlayer_text` writes the planned lines on empty pages with the same boxes and rotation and
  reads them back with the function that verifies the derivative. Known cases are compatibility
  ligatures such as U+FB01, characters outside the BMP, NUL, and lines of whitespace only.
  Each page is judged alone, also when it has more characters than one font can hold. The pages
  of a long output go to several workers, at most 256 KiB of planned pages (their JSON in UTF-8)
  each. A page that alone is larger has this reason too. The 65,536 characters at which
  recognition stops for a page fit when they are printable characters of the BMP.
- `reserved_font_resource`: the page already has a font resource named `/SPCAPText`.

`ocr_truncated: true` marks a page whose OCR output hit its bound, in the plan and in the
manifest; text beyond the bound is missing there. The field is absent on every other page, so
their plans and manifests keep their bytes. Missing line confidence or empty line text is
an input error. Every page with OCR lines records `ocr_confidence` and `min_confidence`, even
when native/hybrid policy skips it; both are null with no lines. `line_count` counts written
lines and is zero for skips. This confidence gate is a heuristic, not correctness assurance:
Tesseract may still give incorrect high-confidence text; orientation detection is opt-in via
geometry rules, not a correctness guarantee. The output is `searchable-K.pdf` for the corresponding `result-K.pdf` only
when at least one page adds a layer; numbering preserves gaps. All-skipped plans still produce
metadata and a receipt, but no PDF. The manifest repeats the bindings and decisions under each
result's `output`, with the derivative hash or null and worker-reported engine versions. COMPLETE
binds the plan digest, exact manifest bytes, and every derivative name/hash (possibly none).

### Font, geometry and worker verification

Only the worker reads Tesseract's `pdf.ttf`, from the fixed directory list used for tessdata.
Its SHA-256 appears in the plan and manifest and is rechecked during transformation and fresh
verification. No font is vendored, downloaded or substituted. The font is embedded as
Type0/Identity-H with a CIDFontType2 descendant, an explicit CID-to-glyph map to Tesseract's
synthetic glyph 1, and a ToUnicode CMap. PDFium does not give back characters outside the BMP
from such a map, so planning skips a page with one.
Glyph 0 has no metrics and caused PDFium to drop rotated text; glyph 1 supplies the required
synthetic bounds. Rendering mode 3 makes the text invisible. The reserved resource `/SPCAPText`
is added to a page-local shallow copy of its resource/font dictionaries; planning skips a page
that already has it, and Apply never overwrites it. See the [font license inventory](native-licenses.md).

`textlayer_stream.program` converts each ordered OCR quad (displayed TL/TR/BR/BL) from unrotated
MediaBox/top-left points to user space `(mx0+x, my1-y)`. The baseline starts at BL; font size is
the TL–BL edge length, the Tm right/up vectors are normalized TL–TR and BL–TL edges, and
`Tz = 100 * width / (character_count * font_size)` with explicit 1000-unit CID advances.
This retains the observation raster's reading direction: the polygon already undid its /Rotate.
Applying /Rotate again would double-rotate the text. A subsequent composition rotation rotates
the visible page and layer together. OCR's PDFium MediaBox measurements may differ from qpdf
by float32 precision; geometry binding tolerates at most 0.001 point per coordinate. Content
and source digests still use the exact canonical qpdf MediaBox, with no tolerance.

The writer wraps each add page as `[P, original streams…, L]`: P is exactly `q\n`, and
L begins with `Q\n` to restore the incoming CTM, clipping and text state. The original streams'
bytes are never changed. Only the first operator of L may be `Q`; the remainder allows
`BT ET Tf Tr Tz Tm Tj TJ`, with `Tr 3`, one text object per line and deterministic CID strings.
A planning worker parses the concatenated original program with pikepdf, including inline images:
q/Q depth must never go negative and must end at zero, with no open text object. Malformed BT/ET
also fails. Otherwise eligible pages skip as `unbalanced_graphics_state` (including CLI counts).
Traversal is capped at 100,000 instructions/page; parsing/decompression is additionally bounded
by worker memory/CPU/wall limits. Apply/resume reconstructs this inventory and the complete plan
against the hash-bound run, and the writer/verifier recheck add-page balance. A stale plan cannot
bypass it. Run-output inventory uses the plan/3 cap of 5,000 pages (source inputs remain 1,000).
A separate fresh worker receives both snapshots and verifies the prefix, page count/order/rotation,
every original stream, the middle-stream-plus-MediaBox source digest, the last-stream hash and
exact program, and the parsed operator allowlist/mode. Skipped pages retain their source digest.
Structural checks fingerprint the catalog and complete page dictionaries, excluding only Contents
and the intended font entry, independently of object numbering; actions, names, forms and page
metadata must remain unchanged. Existing resource graphs are also compared;
resource streams use decoded bytes where qpdf supports the codec, otherwise identical encoded
bytes and codec settings (for example DCT images). Graph checks fail closed after 64 indirect
ancestors or 100,000 visited objects. The embedded font graph must equal the planned font.
PDFium then independently extracts every planned line with whitespace-normalized comparison.
For each planned line, its non-whitespace character-box corners must lie within its user-space
quad, with perpendicular outward tolerance `max(2 pt, 10% of line height)` per edge. A placement
mismatch is `OUTPUT_INVALID` even when extraction succeeds. Canonical plan.json and manifest.json,
including trailing newlines, must each fit the status/resume readers' 8 MiB cap before metadata
publication and completion. Any failure leaves no completion receipt. All native work stays behind the existing sandbox,
seccomp, worker byte/resource bounds and per-Apply deadline, without a policy change.

The existing run journal, exclusive links, writer lock, read-only resume preflight, and
completion-last publication are reused. Adopted PDFs are freshly verified before cleanup;
verified published bytes/inodes survive resume. `corpus.eval_textlayer` runs the entire CLI
pipeline on the scanned OCR sheet and its rotated copies, measures extracted text against the
reference, reports the orientation-corrected upside-down scan's `add` decision and extracted-text quality, includes a scanner stream with top-level cm and no q/Q, reports maximum outward character
placement error in points, and checks 150-DPI pixel identity in a separate PDFium process. Synthetic evidence
is not a universal rendering/PDF-feature certification or a private-pilot measurement.

## Spool intake (S2b)

Storage ownership, retention holds and the read-only inventory of intake, acknowledged
deliveries, quarantine, run artifacts and recognition caches are documented in the
[storage lifecycle](storage-lifecycle.md).

Intake is
parser-free: it copies, hashes, and records bytes; it never opens a document with a native
engine, so it needs no worker and works for files a later step cannot process.

- `intake_spool` classifies the spool top level through directory descriptors. Dotfiles and
  `.part`/`.partial`/`.tmp`/`.crdownload`/`~` names are in progress, `acknowledged` is reserved,
  regular files are single deliveries, and directories are batches that wait for `intake.json`
  (`intake/1`). A batch listing must be exactly the marker plus the listed files; it is checked
  before and after copying. Nothing is secured partially.
- `intake_snapshot` opens each source `O_NOFOLLOW | O_NONBLOCK`, copies it into
  `STORE/staging` while hashing, fsyncs, and compares `(dev, inode, size, mtime_ns, ctime_ns)`
  on the held descriptor and on the path. Any difference is `waiting: unstable`. `--min-age`
  (default 5 s) is a settling hint for non-compliant producers, never proof of completeness; it
  does not protect against a producer that pauses while its file is open (the ES-C380W paused
  about 75 s in the device test). Such producers go through the scanner promoter.
  `media_type` comes from magic bytes; unknown types are secured as `application/octet-stream`.
- `intake_store` publishes `originals/<sha256>` by exclusive hard link (an existing original is
  re-hashed before reuse; the manifest is stored as an original too), then the
  `intake-record/1` with canonical JSON, file and directory fsync. The record is the
  durable-intake boundary. `intake-ack/1` is published only after the source was moved.
- `ingest` runs one round under the store lock and the spool lock
  (`SPOOL/.spcap-ingest.lock`): clean staging and record temporaries, publish acks for records
  whose files already sit in `acknowledged/<id>` (also finishing an interrupted single-file
  link/unlink move by inode identity), then secure and acknowledge each complete delivery. An
  unacknowledged record with the same kind, spool name, marker hash, and ordered
  `(name, sha256)` list is reused instead of duplicated. The move re-verifies the snapshot,
  then moves the single file or batch directory with one `renameat2(RENAME_NOREPLACE)` and
  compares the moved inode (and a batch's listing and file identities) with the snapshot. A
  replacement that slipped in is renamed back without clobbering; the result is
  `blocked: ack_conflict` and the record stays unacknowledged. Nothing is unlinked by name. On a
  filesystem without `RENAME_NOREPLACE` (for example CIFS or NFS), a single file is linked into
  `acknowledged/<id>`, then its spool name is atomically renamed to `.spcap-moving-<id>`; that
  hidden name is unlinked only when it is the inode already safe in `acknowledged/`, otherwise it
  is linked back without clobbering. The next round settles a leftover hidden name the same way
  (`intake_move`, `fs_linux`). Lock files are opened read-only, so they cause no inotify wake-ups.
- Store modes: by default directories are 0700 and files 0600. With `--group-read` (`ingest`,
  `watch`; plumbed as `group_read` through `IntakeStore`) the store root, `originals/`, and
  `intakes/` that this call creates are 0750, and every file that is readable store content
  (originals, records, acks) is exactly 0640, set with `fchmod` so the umask cannot strip bits.
  `staging/` stays 0700 and `lock` 0600. Existing directories are never chmodded, and the code
  never sets a GID: the group comes from a setgid parent directory on the host. A reader
  (Iceshelf, another UID in the reader group) must only read `originals/` and `intakes/`,
  never take the lock or write.
- `watch` runs a round, then sleeps until an inotify event (0.5 s debounce), the interval, or a
  stop request. Events are only wake-ups. Waiting batch directories are watched as well; when
  only time-based reasons (`settling`, `unstable`, `vanished`) are waiting, the next round runs
  after `min(interval, max(1 s, min_age))`. Without inotify the loop polls and warns once on
  stderr. `inotify_linux` uses ctypes on libc and adds no dependency.

Report reasons are fixed literals. Waiting: `settling`, `unstable`, `vanished`, `incomplete`,
`in_progress`. Blocked: `unsafe_entry`, `invalid_name`, `invalid_manifest`, `manifest_mismatch`,
`unexpected_entry`, `too_large`, `unreadable`, `ack_conflict`. Limits: 128 MiB per file (the
input limit), the plan/3 input count per batch, 1 GiB per batch, 1 MiB per manifest. A corrupt
original or an ack without a record stops the round with `CaptureError` instead of hiding it.
Fault points `ingest-after-original`, `ingest-after-record`, and `ingest-after-move` reuse the
launcher-only authorization of `resume.fault_point`.

Residual risks: if a producer replaces a source twice within the move window, the second
replacement can remain visibly in `acknowledged/<id>` or as `.spcap-moving-<id>` and is reported as
`ack_conflict` until an operator resolves it (kept, never deleted); the fallback is tested by
forcing it, not on a real CIFS/NFS mount; a source mtime in the future keeps a file settling; `acknowledged/` grows without retention; power-loss durability
follows the same fsync assumptions as Apply.

## Scanner promoter (S5b, #23)

[ADR 0004](decisions/0004-pilot-operating-profile.md#delivery-paths) holds the owner
decisions. `iceshelf-capture promote STAGING SPOOL --state STATE` feeds the spool from a producer that writes
under the final name. It changes nothing in the spool contract: it is just another compliant
producer that renames complete batch directories in.

- `promote` holds the three directories by descriptor, requires them to be distinct, not nested,
  and on one filesystem, takes `STATE/lock`, and creates `STATE/receipts` and
  `STATE/quarantine`. The staging watch is pinned through `/proc/self/fd`. Without inotify, or
  when the watch is lost (`IN_IGNORED`, `IN_DELETE_SELF`, `IN_MOVE_SELF`), it stops with
  `CaptureError`; polling cannot observe a close.
- `promote_state` is a pure state machine over inotify events. `CREATE`/`MODIFY` mean writing,
  `CLOSE_WRITE` and `MOVED_TO` mean closed with the identity at that time, `ATTRIB` after a close
  restarts the quiet period, `DELETE` and `MOVED_FROM` withdraw the name, and `IN_Q_OVERFLOW`
  marks every name unobserved. Events caused by the promoter's own renames are matched by their
  rename cookie and ignored.
- A round lists staging (dot and in-progress names are ignored, non-regular entries are reported
  as blocked). A name present at start, after an overflow, or without a recorded close is
  quarantined as `unobserved_close`. Such an obligation is keyed by the file's `(dev, inode)`, not
  by its name or a queued close event: it survives later rounds, a repeated overflow, and a
  rename inside staging, and is retired only when that occurrence is quarantined or has left
  staging; a genuinely new inode under the same name follows the normal close rules (#99).
  On a filesystem that reuses a freed inode number at once (ext4), a new file can get the
  number of an occurrence that left before the next quiet scan and inherit its obligation;
  that can only add an `unobserved_close` quarantine (#9).
  Directory listings are not atomic, so a missing name is never taken as proof that an
  occurrence left: the overflow rescan is repeated (at most three passes per event drain) until
  a list-and-stat pass sees no missing name and is followed by no namespace event (create,
  delete, move, overflow), and nothing is promoted while that proof is pending. Obligations are
  pruned only by such a quiet scan; under sustained staging activity they are kept longer, which
  can only add `unobserved_close` quarantines. An occurrence that leaves staging before the
  overflow is processed and comes back after a quiet pass arrives as an atomic rename and is
  accepted as completion evidence, like any other rename into staging (owner decision
  2026-11-01, ADR 0004); identity and bytes are re-checked before the handover.
  A closed file waits for the quiet period (default 30 s),
  then needs an unchanged `(dev, inode, size, mtime_ns, ctime_ns)`, a valid UTF-8 name other
  than `intake.json`, an mtime not in the future, a size between 1 byte and the 128 MiB input
  limit, a stable bounded read, and a passing isolated inventory. `INPUT_REJECTED` and
  application `CaptureError` quarantine the file as `inspect_failed` as before. Inspection
  `WORKER_TIMEOUT` and `RESOURCE_LIMIT` now also quarantine as `inspect_failed`, preserving
  the actual `error_code` in the receipt, and continue with the next file (#97). All other
  isolation errors, including `ISOLATION_UNAVAILABLE` and `WORKER_PROTOCOL`, still propagate
  immediately without moving that file.
- The session-scoped circuit breaker counts consecutive completed `inspect_failed` quarantines
  with `WORKER_TIMEOUT` or `RESOURCE_LIMIT`, across rounds and mixing both codes. The Python
  `Promoter` and `promote` keyword `max_consecutive_failures` and CLI
  `--max-consecutive-failures` accept a positive integer (default 3). After publishing the
  limit-hitting quarantine receipt, a fixed, non-echoing `CaptureError` naming the limit stops
  the daemon non-zero; subsequent files are left untouched. Only a successfully promoted file
  resets the count. Rejections, unstable files, waiting, and idle rounds neither count nor
  reset: none proves that inspection and handover recovered. A quarantine rollback or a moved
  file that fails the identity re-check does not count either: the original inspection failure
  cannot be assigned to that disposition. The counter is not persisted and restarts at zero.
- Every listing of a long-held directory descriptor (staging, receipts, quarantine, spool,
  batches, the eSCL request queue) first rewinds it with `lseek(fd, 0)`. Without the rewind, a
  repeated listing on Btrfs was observed to miss entries created after the first one (#101).
- `promote_move` hands over in this order: receipt `<id>.promoting.json`, directory
  `SPOOL/.spcap-promote-<id>`, `renameat2(RENAME_NOREPLACE)` of the file into it with an inode
  check, `intake.json` with name, size, and `sha256`, rename of the directory to
  `SPOOL/scan-<id>`, receipt `<id>.promoted.json`. The moved entry must be a regular file with
  the inspected `(dev, inode)` and bytes; anything else is renamed back to staging, and the
  promotion closes as `unstable` with the moved entry's identity and no hash. A regular file
  is then quarantined. An entry that is not a regular file is not hashed and stays in staging
  (`stayed_in_staging`, no location), where the promoter's next round blocks it like any other
  non-regular entry (#9); ext4 can give such an entry, for example a swapped-in symlink, the
  inspected file's freed inode number at once. In `escl-pull` the entry stays in
  `STATE/downloads` until the next start quarantines it as `interrupted`. The rollback comes
  before the receipt: a crash between the two leaves the `promoting` receipt unresolved for an
  operator (see startup recovery below). A crash after the move out of staging and before the
  rollback leaves the entry in the hidden directory, where startup recovery quarantines it as
  `unstable`, whatever its type.
  Quarantine renames the file to
  `STATE/quarantine/<id>-<name>` (basename truncated to 255 bytes; the receipt keeps the full
  name and its bytes as hex) and publishes `<id>.quarantined.json`. Receipts
  (`promote-receipt/2`) are published by exclusive hard link and never rewritten. `/2` adds
  optional nullable `error_code` (an allowlisted isolation code, not exception text); readers
  still accept `/1` receipts without it. New receipts from the shared handover, including eSCL,
  use `/2`, including new terminal receipts recovered from `/1` promoting records; existing
  receipt files are not rewritten. External strict readers must support `/2` before upgrade. The spool `intake/1` contract is unchanged. There is no copy
  fallback: `EXDEV` or a missing `RENAME_NOREPLACE` stops the promoter.
- After a quarantine rename, `quarantine_file` compares `(dev, inode, size, mtime_ns)` of the
  moved file with the identity the decision was based on (#57). A changed entry counts as a
  replaced inode (a WebDAV endpoint renaming the real upload over its placeholder) when its
  `(dev, inode)` differs or when it is not a regular file: ext4 can give a new entry, such as a
  swapped-in symlink, the freed inode number at once, and only a regular file can be the
  inspected file changed in place. A replaced inode is renamed back into staging with
  no-replace and keeps its completion evidence only if that evidence describes the same inode
  and no overflow occurred; it then waits for a fresh quiet period. If the name is taken again,
  or the same inode changed in place, the file stays quarantined as `unstable` with the moved
  file's identity and size; a receipt never carries a reason, error code, or hash that belongs
  to other bytes.
  A crash after the move is recovered as `unrecorded`; a crash after the rollback leaves the
  file in staging, where the startup rule quarantines it as `unobserved_close`.
- `iceshelf-capture promote --check` takes the lock, runs the same layout checks, and renames a hidden probe
  with no-replace from staging to the spool, to `STATE/quarantine`, and back to staging, then
  deletes it. It prints `promote-check/1` with one entry per rename (`ok`, `errno`) and exits
  non-zero on any failure. It does not recover, promote, quarantine, or write receipts. This is
  the deployment acceptance for "one mount in every namespace": the start check compares only
  `st_dev`, and a real cross-mount rename would otherwise fail first at a promotion.
- Startup recovery completes or quarantines (`interrupted`) every promotion without a final
  receipt, records quarantine entries without a receipt as `unrecorded`, and then treats every
  file in staging as unobserved. A terminal receipt states only a location that recovery has
  proven against the `promoting` receipt: the original inode with its size and `sha256` and the
  exact batch listing under `scan-<id>`, the hidden directory, or `acknowledged/<intake-id>`
  (intake consumed the batch before the restart: `promoted` with that location and
  `stayed_in_staging=false`); a claim of continued staging or quarantine likewise re-checks the
  original. The inspected inode found there with other bytes (it changed after the
  inspection, for example during the `unstable` path) is recorded as `unstable` with its current
  identity and no hash. Recovery recognizes the inspected inode by `(dev, inode)` and states a
  location for the inspected bytes only with a regular file that holds them (#9). It takes the
  identity and the bytes from one open file and checks afterwards that the batch name still
  refers to it, so a file replaced during recovery, even with the same bytes, is not recorded as
  `promoted`. In `scan-<id>` or a hidden directory with its manifest, anything else stops
  recovery for an operator, as does a batch directory or `intake.json` that is a symlink; the
  stop names the receipt (below). An unrecorded quarantine entry that is not a regular file,
  including a symlink, stops recovery with an error that ends with
  `Quarantine entry: quarantine/<name>.`. In a hidden directory without a manifest, anything but a single-link regular file
  with those bytes is quarantined as `unstable` with its own identity and no hash, even with the
  receipt's inode number, size, and mtime. Known limit (#9): ext4 can give a new regular file
  the inspected number once the inspected inode is gone, for example after a delivered batch
  was deleted. Recovery cannot tell that file from the original: with the same bytes it can
  count as the original, and with other bytes, a single-link file in staging or quarantine is
  recorded as the inspected inode changed in place (`unstable`). Telling them apart would need
  the inode generation or birth time in the receipt. Anything else, including an ambiguous or
  unopenable location, raises an
  "unresolved" error: no terminal receipt is written, the `promoting` receipt stays, and the
  promoter does not start until an operator resolves it (#102). The error ends with
  `Promotion receipt: <id>.promoting.json.`; while it stands, neither `iceshelf-capture promote` nor
  `iceshelf-capture escl-pull` hands over new scans. To resolve it, the operator stops the producer, finds
  the occurrence named by the receipt's `staging_name` and `sha256` (staging, quarantine, the
  spool, or elsewhere), and either restores the proven state or keeps the file safe outside the
  promoter roots and moves the `promoting` receipt out of the receipts directory as a record;
  the next start then recovers the remaining receipts. This fail-closed stop is the pilot
  policy (owner decision 2026-11-01, ADR 0004). A hidden batch may hold one publication
  temporary `.spdf-<32 hex>` from an interrupted manifest link; recovery removes it only when it
  is a regular, owner-only (0600) file of the promoter's user whose bytes equal the manifest
  derived from the receipt, with link count 1 before the link or 2 with `intake.json` on the same
  inode after it, and the source matches the receipt; otherwise it stays and recovery stops
  (#100). Fault points `promote-after-receipt`, `promote-after-move`,
  `promote-after-manifest`, `promote-after-publish`, and `promote-after-quarantine-move` reuse
  the launcher-only authorization of `resume.fault_point`.

Residual risks: a producer that reopens a file without an event after its close can still
write after the hash; intake then reports `manifest_mismatch` and keeps the batch. A PDF that
crashes the isolated parser stops the promoter; after a restart it is quarantined as
`unobserved_close`. Timeout/resource-limit failures are quarantined immediately and stop the
promoter only when its consecutive-failure breaker trips. Double feeds (T5) are not detectable here. A partial file
left without a delete (T8) is caught only by the isolated inspect: truncated prefixes of real
scans were rejected offline, but the device's behaviour on a Wi-Fi loss is unmeasured. On the WebDAV path an interrupted body never
becomes visible; a leftover placeholder is quarantined if it is empty or fails the inspect. The
owner skipped T5 and T8 on 2026-10-26 and accepted these risks (ADR 0004). Quarantined
files and receipts have no retention; the owner removes them.

## eSCL pull adapter (S5b, #58)

`iceshelf-capture escl-pull DEVICE_URL SPOOL --state STATE --pin SHA256` runs one scan job on an eSCL device
and hands an accepted PDF to the spool exactly like the promoter. It is a device producer outside
the processing core (ADR 0004 amendment 2026-10-26):
`escl_protocol`, `escl_pull`, `models_escl`, and `cli_escl` use only the standard library, and a
test parses every other module except the CLI entry point (which registers the command) to prove
the core never imports them. The deterministic baseline
stays network-free.

- **Transport.** One `HTTPSConnection` per request, TLS 1.2 or later without CA or host-name
  checks; instead the SHA-256 of the peer's DER certificate must equal the configured pin
  (`:` separators allowed) after the handshake and before any request byte, on every connection
  including retries and polling. There is no trust-on-first-use. The `Host` header carries the
  port. Every request has a deadline (`--timeout`, default 10 s); `NextDocument` has its own
  (`--document-timeout`, default 300 s) because the device blocks it until the whole PDF is ready.
  503 is retried up to `--max-attempts` (default 4) with `Retry-After` capped at 2 s. XML bodies
  are capped at 1 MiB, DTDs and entities are rejected, and job URLs must stay on the device's
  scheme, host, and port under `/eSCL/ScanJobs/<id>` (no `.`, `..`, or percent escapes).
- **Job.** Precheck `ScannerStatus` (`Idle`, `ScannerAdfLoaded`; otherwise `refused` without a
  job); create the job (feeder, duplex or simplex, resolution, color mode, PDF, and always one
  explicit scan region, see below); poll
  `ScannerStatus` every `--poll-interval` (default 1 s) in a background thread and record every
  `AdfState` and this job's `JobInfo`; fetch documents until 404 into `STATE/downloads` under a
  hidden `.download-` name with the 128 MiB input limit, fsync, then rename; one job is bounded
  to 2 documents and 128 MiB in total (`MAX_JOB_BYTES`, the single-input limit): a chunk that
  would push the job past the byte budget is discarded mid-download (`too_large`, no partial
  retained), and a further `NextDocument` 200 after either cap stores no body and raises
  `document_count` (404 ends the job normally). One rejected job therefore retains at most the
  budget, and there is no cross-job quota: the next job starts with a fresh budget. Sizing: ADR
  0004 records 0.57–0.67 MB per page, so a 50-sheet duplex stack of 100 pages is about 57–67 MB
  in one PDF, under the 128 MiB budget, which equals the single-input limit; wait (bounded) for a
  terminal `JobState`; send `DELETE` (404 tolerated) for every job whose create request returned a
  URL that passed validation, also on errors, `SIGTERM`, and `SIGINT`. When that request fails
  after the device may have accepted the job (timeout, stop signal, missing or unsafe `Location`),
  no `DELETE` is sent and the error ends with `The scan job may remain on the device.` The same
  notice ends the error when the `DELETE` itself fails, also when closing the state directories
  fails after it.
- **Stop signals.** The handler only records `SIGTERM` or `SIGINT`; it raises solely inside a
  call that waits for the device or the status poller (connect, answer, body, retry delay),
  never inside the `DELETE`, and at most once. The cleanup of a request or a download lies
  outside these calls, so no signal cuts it short. The isolated inspect checks the record while
  its worker runs and then ends the worker's process group; everywhere else the pull checks it
  at defined points. A signal between the create answer and the download is therefore raised
  where the `DELETE` follows (#84). Every stop before the hand-over is reported as `failed` with
  reason `transport_error` and the signal's name, also when it arrives during the quarantine;
  the request log then holds a `DELETE`, or the error ends with the notice above. Completed
  documents go to the quarantine. If the isolation itself is unavailable the reason stays
  `inspect_unavailable`, and the error still names the signal. The hand-over starts with the
  last check, right before its first durable receipt: from there it is finished and reported as
  what it became. A conflict that is found before that check is no started hand-over. The CLI
  applies the same rule once more after it has removed its handler, so a signal that arrives
  while the report is built is named as well. A signal after that waits until the report is
  written and then ends the process as for any other command. The helper threads (the status
  poller and every request's deadline timer) start with both signals blocked, so the kernel
  delivers them only to the main thread and a blocking `NextDocument` read ends at once. The
  `DELETE` that follows is bounded by `--timeout`, not by `--document-timeout` (#210), and after
  a stop it does not wait for a status request that is still open. The CLI installs the handler;
  a library host passes a `StopRequest`, installs its `receive`, and calls `escl_pull.stopped`
  after removing it.
- **Acceptance gate.** The names that `download()` completed are the job's document evidence and
  are cross-checked against a rewound listing of `STATE/downloads` before the hand-over (#101).
  Hand over only if `JobState` is `Completed`, exactly one document arrived,
  it passes the isolated inspect, its page count equals `ImagesCompleted`, and every `AdfState`
  seen was `ScannerAdfLoaded`, `ScannerAdfEmpty`, or `ScannerAdfProcessing` (jam, mispick,
  multipick, open cover, and any unknown state fail). Otherwise the documents go to the
  quarantine with a reason (`job_not_completed`, `adf_fault`, `image_count_mismatch`,
  `document_count`, `too_large`, `inspect_failed`, `transport_error`, `handover_failed`); without a
  document (empty ADF, panel cancel) nothing is written (`no_document`). Only `ISOLATION_UNAVAILABLE` from
  the isolated inspect (the host cannot isolate at all) is infrastructure: outcome `failed`, reason
  `inspect_unavailable`, `error` `ISOLATION_UNAVAILABLE`, nothing handed over or quarantined. The
  scan stays in `STATE/downloads`; the next run quarantines it as `interrupted`. Every other
  inspect error (`INPUT_REJECTED`, `WORKER_TIMEOUT`, `RESOURCE_LIMIT`, `WORKER_CRASH`,
  `WORKER_PROTOCOL`, `OUTPUT_INVALID`) is a per-file quarantine with reason `inspect_failed`,
  and `error` carries the isolation code so it does not read as a plain defective PDF. The
  per-file policy for `iceshelf-capture promote` is decided as option C (#97): quarantine timeout/resource
  failures and count them toward its circuit breaker. The eSCL adapter retains the per-file
  handling above without a breaker; the breaker is promote-only. The eSCL receipt's quarantine
  reason stays `inspect_failed`; the isolation code appears only in the report's `error`.
  The `error` text of a report is published to the requester group, so it never contains host
  paths: operating-system errors appear as their errno name (for example `ENOENT`).
- **Hand-over.** The promoter's `Handover` with `STATE/downloads` as staging and
  `STATE/receipts` and `STATE/quarantine` beside it: receipt, hidden batch directory, no-replace
  rename, `intake/1` with `sha256`, publish. Startup runs the hand-over recovery, then quarantines
  every download still in `STATE/downloads` as `interrupted` and deletes partial `.download-`
  files. A download interrupted after its `promoting` receipt therefore gets two receipts: the
  recovery closes the old one as `interrupted` with `stayed_in_staging`, and the quarantine
  writes a new one with the location (the promoter has the same pattern with `unobserved_close`). `STATE/lock`
  refuses a second run on the same state directory (one state directory per device).
- **Scan region (#131, 0.1.0a14).** Every `ScanSettings` body carries exactly one
  `pwg:ScanRegions/pwg:ScanRegion` with `pwg:ContentRegionUnits` `escl:ThreeHundredthsOfInches`
  and `XOffset`, `YOffset`, `Width`, `Height` in 1/300 inch. The unit does not scale with the
  requested resolution. Default is A4 (`0`, `0`, `2480`, `3508`); without a region the Dev
  device scanned its maximum feeder length, 8.5 × 15.5 in (Iceshelf #927). `--region a4` or
  `--region WIDTHxHEIGHT[+X+Y]` sets another region; a longer region is passed through unchanged
  (no A4 cap, no trimming). Width and height must be positive, offsets non-negative, and
  offset plus extent at most 3600 (12 in) wide and 36000 (120 in) long; an invalid region is a
  `configuration_error` (exit 4) before any lock, directory, or device contact. Element names
  follow the PWG semantic model (`ScanRegions` is a `pwg` element; `ContentRegionUnits` is a
  namespaced keyword) and the eSCL reference client sane-airscan (`airscan-escl.c`, HEAD
  `1d8f1f8`, 2026-11-02); issue #131's wording `scan:ScanRegions` is not used. The body declares
  fixed prefixes `scan`, `pwg`, and `escl` (same URI as `scan`) so the keyword is a resolvable
  QName; before 0.1.0a14 ElementTree's `ns0`/`ns1` prefixes were sent. Automatic length
  detection is not used: no eSCL capability documents it, and `MaxHeight` alone does not prove
  it.
- **Report.** One `escl-pull/1` JSON object (outcome, job URL, final job state,
  `ImagesCompleted`, `AdfState`s seen, documents, reason, receipt). Exit codes: 0 promoted,
  2 quarantined, 3 `no_document` or `refused`, 4 failed (transport, TLS, pin, protocol,
  configuration, interruption), 5 state lock held.

The eSCL quarantine reasons extend the original `promote-receipt/1` `QuarantineReason`;
new receipts use `promote-receipt/2` as described above, not an unchanged receipt schema.
The nested receipt in `escl-pull/1` reports and `escl-result/1` files therefore changes to
`schema_version: promote-receipt/2` with a new `error_code` key (null when unset), without
bumping either outer schema. Iceshelf's reader
(`backend/app/capture/escl_requests.py`, `_ReportView`, `extra="ignore"`) reads only `outcome`
and `reason` from the nested report and is unaffected. External strict receipt readers must
support `/2` before upgrade; older readers can also reject the extended quarantine reasons.

Residual risks: eSCL has no authentication, so any LAN client can start jobs or poll job URLs
until the owner restricts it (device IP filter or a separate network segment). E4 (jam) and E5
(double feed) are unmeasured on the device; the gate rejects any state it does not know, but it
cannot detect a double feed the device does not report. The trigger from Iceshelf is the
file queue below (#59).

### eSCL request queue (#59)

Iceshelf must not run the adapter itself: it needs the spool owner's rights and the state
directory. `iceshelf-capture escl-queue REQUESTS RESULTS SPOOL --state STATE --device-config FILE [--once]
[--interval SECONDS]` therefore runs as the spool owner next to `iceshelf-capture watch` and calls the
`escl_pull` function (not a subprocess) for each request. It lives in `escl_queue` and
`escl_queue_models`, outside the processing core like the rest of the adapter.

- **Who writes what.** Only the Iceshelf service account may write `REQUESTS`; directory
  permissions are the access control (the queue does not authenticate a writer). Only the queue
  writes `RESULTS` and `REQUESTS/done` (created 0750). Results are published exclusively with
  `write_new_json` with an explicit mode 0640 (`Queue.publish`, so the requester's group can read
  them) and never replaced.
- **Credentials never come from a request.** `--device-config` (`escl-devices/1` or
  `escl-devices/2`, at most 64 KiB, strict) maps an alias to `url` (HTTPS), `pin` (same format as
  `escl-pull --pin`, checked with the transport's own validation), and `allowed` (`duplex` bool,
  non-empty `resolutions` and `colors`). `escl-devices/2` (0.1.0a14, #131) adds an optional
  per-device `region` (`width`, `height`, `x_offset`, `y_offset` in 1/300 inch, the bounds of
  `--region`); without it, and always under `escl-devices/1`, the device scans A4. A `region` in
  an `escl-devices/1` file is invalid. Reader behavior: 0.1.0a13 and earlier reject an
  `escl-devices/2` file as an invalid config before any request (fail closed) and scan without a
  region; 0.1.0a14 reads both versions. `escl-request/1` is unchanged, so Iceshelf needs no
  change: its requests scan the device's configured region. A request only names the alias and options; an unknown alias or a disallowed option
  is `request_invalid`. An invalid config stops the queue before any request is touched.
- **Request.** `REQUESTS/<request_id>.json`, `escl-request/1`: `request_id` (lowercase UUID equal
  to the file stem), `device`, `options` (`duplex`, `resolution` 100/200/300/600, `color`
  grayscale/rgb/bw), `created_at` (timezone-aware). Unknown fields are rejected. Files are read
  with `O_NOFOLLOW`, must be regular, and are limited to 64 KiB; dot-files, names not ending in
  `.json`, and names that are not a safe identifier are ignored. A symlink, FIFO, oversized,
  malformed, or otherwise invalid file with a safe name gets a `request_invalid` result and is
  moved to `done/` without being executed. Writers publish by renaming a dot-file.
- **Order and locking.** Per pass: recover `running` markers, answer files that already have a
  result, answer invalid files, then run valid requests by `created_at` and name, one at a time.
  `STATE/queue-lock` admits one queue per state directory (exit 5 otherwise); `escl_pull` still
  takes `STATE/lock` per job; while a plain `escl-pull` holds it, nothing is scanned and the
  request stays pending for the next pass (no result, marker removed). A non-file entry at a
  request's result name (for example a symlink) blocks that request without running it until an
  operator removes the entry. If such an entry appears during the scan, the request and its running
  marker stay in place until the result can be published. The running marker and its directory are
  fsynced before the scan.
- **Result.** `RESULTS/<request_id>.json`, `escl-result/1`: `request_id`, `device`,
  `finished_at`, `outcome`, `exit_code` (the `escl-pull` code; null if nothing ran), `code` and
  `message` (`request_invalid`, `interrupted`), `report` (the `escl-pull/1` report as produced;
  no document content; its `job_url` is the scanner origin plus the job path, and the pin is not
  a result field), and `smartpaper_capture` (package version). The result is the commit
  point: a request whose result exists is moved to `done/` and never run again. Moves use a
  no-replace rename; if `done/` already holds that name, a suffix keeps both.
- **Crash safety.** `escl_pull` is not safe to repeat blindly: a second run would scan whatever
  paper is in the feeder and could hand over a document nobody requested. Before a scan the queue
  writes `STATE/queue-running/<request_id>.json`; it removes it after the result is published and
  the request archived. On restart a marker without a result becomes `failed` with code
  `interrupted` (outcome unknown, check the spool and `STATE/quarantine`) and is not re-run.
- **Signals and output.** `SIGTERM` and `SIGINT` finish the current request (bounded by the
  `escl-pull` timeouts) and then stop; `SIGKILL` is covered by the marker. Each result is also
  printed as one JSON line on stdout. The device URL and certificate pin come from the local
  configuration, never from a request. The returned job URL includes the scanner origin and job
  path; the pin is not returned.

The same `escl-result/1` files are the only answer channel to Iceshelf; the spool batch
remains the only document channel.

## Scan-to-email receiver (S5b, #67)

No deployment uses this receiver: the owner closed #67 on 2026-11-05 because scanner intake moved to
the Iceshelf `scan` profile, which has no SMTP receiver. The command stays available.

`iceshelf-capture mail-receive --staging STAGING --state STATE --listen HOST:PORT --tls-cert PEM
--tls-key PEM --allow-client IP --recipient ADDRESS --account-file FILE [--max-bytes N]` is a
third push path next to WebDAV (#57) and eSCL (#58): the ES-C380W sends one message per job with
one PDF attachment, and the receiver puts that PDF into the promoter's staging directory, where
`iceshelf-capture promote` treats it like a WebDAV upload. Owner decisions 2026-11-02 are recorded in
[ADR 0004](decisions/0004-pilot-operating-profile.md).

- **Placement.** An installed producer outside the processing core, like `escl-pull`. It needs
  the optional extra `iceshelf-capture[mail]` (`aiosmtpd`, Apache-2.0); only the command imports
  it, so `import iceshelf_capture.cli` and the core stay free of it. Without the extra the
  command exits 1 and names the extra.
- **Session checks.** A client address outside `--allow-client` gets `554` before the greeting
  and the connection is closed; the EHLO, HELO, AUTH, MAIL, and DATA hooks check it again.
  STARTTLS is required before any other command except EHLO/NOOP/QUIT, AUTH (PLAIN or LOGIN) only
  inside TLS, and MAIL only after AUTH. The account file holds one line `login:password`; both
  are compared in constant time. Exactly one recipient equal to `--recipient` (case-insensitive)
  is accepted; every `RCPT` command is counted, including those aiosmtpd refuses before the
  handler (syntax, unknown parameters), and any refused one also refuses the message at DATA
  (`554 5.5.3`), so a partial delivery cannot happen. `MAIL` starts the count afresh. Header `From` is not a check. AUTH is limited to 3 attempts per session.
- **Size.** `--max-bytes` (default 30 MiB) bounds the decoded PDF, matching the device's largest
  attachment limit of 30 MB. The SMTP limit (advertised as `SIZE`, enforced at `MAIL FROM` and
  during DATA, `552`) is that size in base64 lines of 76 characters plus 1 MiB for headers and
  the text body. The promoter's own input cap is 128 MiB.
- **Content rule.** The message is parsed with the standard library `email` package only after
  a raw pre-scan bounds what the parser would allocate: the number of multipart declarations and
  boundaries, the delimiter lines of every declared boundary (at most twice the part limit), and
  the header block after each delimiter. A lone CR or an RFC 2231 `boundary*=` parameter is
  `malformed`, so the pre-scan and the parser see the same lines and boundaries. The pre-scan is
  only an early exit:
  the parser enforces the budgets itself through a counting message factory (parts) and its
  `set_raw` (header count and bytes per part), and the total line count is bounded by the base64
  line count of the largest PDF plus 16,384, because the parser keeps one object per line.
  Limits: MIME depth 4, 16 parts, 64 headers and 64 KiB of headers per part. An attached
  message (`message/*`, also each part of a `multipart/digest`) is a leaf of its own and refused
  as `other_attachment`; it is never opened as a container. Body text that merely quotes MIME
  headers is not refused. Exactly one part must declare `application/pdf`, decode without defects,
  and start with `%PDF-`; other parts may only be inline `text/plain` or `text/html` bodies.
  Rejections are permanent (`554 5.6.0`) with a fixed reason: `malformed`, `limits`, `no_pdf`,
  `multiple_pdf`, `other_attachment`, `encrypted` (S/MIME or PGP containers), `not_pdf`,
  `pdf_too_large`.
- **Handover.** Before any activation, the receiver must hold the private mode-0700
  `STAGING/.spcap-mail-private` directory and write the PDF under it (mode 0640, `fsync`),
  holding its descriptor. A pending record goes to `STATE/pending/<id>.json`; the receiver checks
  the temporary name's inode and re-hashes the held file. It opens and checks a read-only
  descriptor for the same inode, then closes the write descriptor before publication so its
  close event stays private. It fsyncs an internal `verified` marker and renames the file with
  `RENAME_NOREPLACE` to `STAGING/mail-<UTC time>-<random>.pdf`.
  After checking the final inode, size, and bytes before acceptance it fsyncs the staging
  directory, then publishes a durable `visible` marker, followed by a digest marker
  (`STATE/digests/<sha256>`) and the receipt (`STATE/receipts/<id>.json`); the pending record
  is then removed. Only then does DATA get `250`. Dot names are ignored by the promoter,
  so a half-written file is never inspected, and the final name appears through a rename, which
  the promoter observes as a completed file. A storage failure before the rename removes the
  pending record first and then the temporary file, and answers `451`. A post-rename check
  mismatch answers `451`; after removing the final name and syncing staging it discards the
  pending record. A removal or sync error keeps the pending record for recovery. If the
  promoter consumes the file in the few syscalls before that check, the response is `451` and
  a retry stages a second copy. Other failures after the rename syscall (directory `fsync`,
  digest marker, receipt) also answer `451` but keep the pending record, because the file may
  already be visible or promoted. After the check, a writer able to change `mail-*.pdf` in
  staging can still replace it during the promoter's quiet period: this is inherent in
  publishing into a shared directory.
- **Receipts.** `mail-receipt/1`: `id` (`ml-<UTC time>-<16 hex>`), `state` (`accepted`,
  `duplicate`, `rejected`, `interrupted`), `reason`, `client_ip`, `message_bytes`, `pdf_bytes`,
  `sha256`, `staging_name`, `duplicate_of`, `recovered`. No headers, addresses, subject, or body
  text. Only authenticated messages that reach the content check get a receipt; session and
  envelope refusals (address, TLS, AUTH, recipients, size) are logged with a reason only. Receipts
  for messages and startup recovery are printed as JSON lines on stdout. Receipts recovered before
  a later delivery are stored in `STATE/receipts` but not printed.
- **Duplicates.** An identical PDF that already has a digest marker is answered `250` with a
  `duplicate` receipt and is not staged again. This covers a resend after a lost `250`; a new
  scan never has identical bytes.
- **Recovery.** `STATE/lock` holds one receiver per state directory. At start every pending
  record is resolved: a remaining temporary always means `interrupted`. With no temporary, a
  `visible` marker proves publication even if the promoter consumed the file. Without `visible`,
  a `verified` marker and a regular final file with matching size and hash prove publication;
  recovery syncs staging before latching this evidence by publishing `visible`. If the file was
  consumed between rename and the `visible` marker, no evidence remains: recovery records
  `interrupted`, permitting a retry rather than a false `250`. Recovery removes a final file only
  when a `verified` marker exists, no temporary remains, no `visible` marker exists, and the file
  does not match. Without `verified`, the rename cannot have happened, so any file at that name is
  left alone. On the removal path, staging is synced before the `interrupted` receipt even if the file is
  already gone. Missing files and symlinks are not matching; other read errors leave the pending
  record for retry, as do removal or sync errors. Recovery syncs staging before the digest and
  recovered `accepted` receipt.
  Unproven publication gets an `interrupted` receipt retaining the hash but without a digest marker.
  Orphan markers and temporaries are removed.
  Recovery also runs before the next delivery when a pending record remains.
- **Shutdown.** `SIGINT`/`SIGTERM` close the listener, wait for a running handover, and refuse
  queued ones (`451`) before the state directory and its lock are released.
- **Logs.** aiosmtpd's own logger (`mail.log`) is silenced completely, because it logs DATA lines
  and AUTH exchanges at DEBUG and client command text at WARNING. The receiver logs reasons, sizes, ids, and hashes, never mail content.
- **Deployment.** Planned as a service next to `promote` that shares its staging volume,
  listens on the local network only, uses a certificate the device validates, and reads the
  account file from a secret store. The address check only holds if the receiver sees
  the device's own address: a container port mapping can rewrite it to a gateway (rootless
  Podman or Docker port handlers, Docker's userland proxy for hairpin traffic), so the
  deployment must verify it, for example with host networking, before setting
  `--allow-client`; a refused connection logs the address it saw. The promoter must be running when mail arrives:
  files already present at its start are quarantined as `unobserved_close`, as for WebDAV.

## Target scope

Further deterministic operations come before AI: multiple-input split/merge, resume,
codes/zones, OCR, and conservative geometry corrections. Reordering and explicit exclusion
are supported by plan/2.
Originals are preserved; exclusion removes a page only from a derivative.

Models get separate tasks: OCR/layout, semantic proposals, bounded
decisions. Jev is an optional candidate for typed decisions, not a
PDF executor and not yet a dependency. Rules, approval, and execution remain application code.
There is no measured winner yet among local parsers, Jev, cloud OCR, and SDKs.
Evaluation corpus, evidence locations, completeness, and error costs determine the selection.

REST (S2d, #15) and MCP (#18) use the same service layer and durable job handles.
`local_only` must also cover follow-up jobs reachable from Iceshelf. No blanket
migration of the existing app or SDK major versions within this repo.
