# PDF support matrix

This page states, for every PDF feature and every operation, what an output contains: the
feature is kept, it is removed and the removal is recorded, or the input is rejected. A
combination without evidence is listed as not verified. It describes `main`.

Three things are not promised: that an arbitrary PDF is preserved, that an output is
sanitized, and that an output is PDF/A. Capture writes normal PDF only; see [PDF/A](#pdfa).

## Operations

| Column | Operation | Contract |
| --- | --- | --- |
| Rotate | Rotation only. The source document is rewritten and keeps its catalog | `plan/1` |
| Reorder | Reorder and exclude pages of one input | `plan/2` |
| Compose | Split into several outputs, merge several inputs, explicit copies | `layout/1`, `plan/3` |
| Deskew | A `~DEG` suffix on scanned or hybrid pages; the plan is otherwise a composition | `layout/2`, `plan/4`, `plan/5`, `plan/6` |
| Text layer | The searchable derivative of a completed composed run (`plan/3` to `plan/6`) | text-layer plan and Apply |

`iceshelf-capture inspect` and `iceshelf-capture inspect --features` only read. The original is never changed.

**Rotation and composition write differently.** Rotation only rewrites the source document.
Every other operation builds a new document: it appends the pages and writes three things
into the new catalog, a rebuilt outline, rebuilt optional content, and a rebuilt form. Nothing
else of a source catalog is transferred. The output report records [feature removals](#removed-with-a-record)
and [catalog losses](#catalog-losses).

**Where a rejection happens.** Planning from a file and Apply both run the checks of this
page. The planning functions that work from an inventory alone do not; Apply then does. At
resume the lock and the journal of the run are checked first, then the same checks follow.
Messages are not stable, codes are. The rejections of this page are preflight checks: they
come before a run directory exists. Other failures of Apply, such as a worker limit or an
output that fails verification, can leave a run directory without `COMPLETE`; read its status
before going on ([consumer contract](consumer-contract.md#outcomes-a-consumer-must-handle)).

**Verification.** A fresh worker verifies every output before `COMPLETE`, also after a resume;
an output that fails it is `OUTPUT_INVALID`. A published file that was changed afterwards
blocks the run (`RUN_BLOCKED`).

**Text layer.** It reads composed runs only. For a rotation-only or reorder run the plan is
refused with a pydantic `ValidationError` that `error_report` classifies as `SCHEMA_INVALID`.

## Outcome by feature and operation

**kept**: unchanged. **remapped**: kept, with targets that point at the pages of the output.
**removed**: absent from the output and recorded in `features.json` under the name given.
**rejected**: the call fails before a run directory exists; the error code is given.
**n/v**: not verified.

| Feature | Rotate | Reorder | Compose | Deskew | Text layer |
| --- | --- | --- | --- | --- | --- |
| Page geometry: MediaBox, CropBox, BleedBox, TrimBox, ArtBox, `/Rotate`, UserUnit, inherited attributes | kept | kept | kept | kept; see [Deskew](#deskew) for the fit that can make page content up to 5 % smaller by default | kept |
| Scanned and hybrid pages: an image that covers at least half of the visible region, alone or with text, also invisible text | kept | kept | kept | kept; text and image turn together. A page with a smaller image is not eligible (`DESKEW_REJECTED`, reason `page_class`) | kept; a hybrid page gets no text layer by default |
| Annotations on a page: link with a URI, text note, file attachment, unknown subtype | kept | kept | kept | as Compose; the deskewed page itself must have none (`DESKEW_REJECTED`, reason `annotations`) | kept |
| Annotation references: reply, popup, page reference, article bead | kept | kept when every referenced annotation and page is in the output; otherwise rejected (`UNSUPPORTED_FEATURE`) | as Reorder, per output; a repeated page has its own annotations, and their references stay on that copy | as Compose | kept |
| Internal link with an explicit destination or a GoTo action | kept | remapped; a link whose target is not in the output is removed (`dead_links`) | as Reorder; a copy targets the first occurrence | as Compose | kept |
| Link through a named destination | kept | rewritten to an explicit destination, then as an internal link; the name tree is removed (`named_destinations`) | as Reorder | as Compose | kept as the explicit link the run holds |
| Outlines | kept | rebuilt per output; an entry that loses its target or its action stays as a title and is recorded (`outline_items`); an unreadable outline is removed whole (`outlines`) | as Reorder; a merged outline over the entry bound is dropped whole (`outline_items`) | as Compose | kept |
| AcroForm fields | kept | rebuilt per output; removed actions and fields without a widget are recorded (`form_actions`, `form_fields`); rejected (`UNSUPPORTED_FEATURE`) when a check box or radio group would be split or the widgets of a button field with options would change their order | as Reorder; also rejected when a page with widgets is repeated within one output, or when inputs that keep fields in the same output share a root field name or have conflicting defaults | rejected for a deskewed page with widgets (`UNSUPPORTED_FEATURE`, not `DESKEW_REJECTED`); kept when the deskewed page has none | kept |
| XFA, also together with AcroForm | kept | rejected (`UNSUPPORTED_FEATURE`) | rejected | rejected | no run exists |
| Digital signature: signature field, `SigFlags`, `/Perms` | rejected (`UNSUPPORTED_FEATURE`) | rejected | rejected | rejected | no run exists |
| Portfolio | rejected (`UNSUPPORTED_FEATURE`) | rejected | rejected | rejected | no run exists |
| Optional content | kept | `/OCProperties` rebuilt per output with the same default visibility; alternate configurations are removed (`optional_content_configs`); rejected (`UNSUPPORTED_FEATURE`) when malformed or ambiguous | as Reorder. An output that combines kept layers of inputs whose default configurations differ in `/Intent` or `/ListMode` passes planning and is rejected by Apply (`UNSUPPORTED_FEATURE`) | as Compose | n/v |
| Tagged PDF: structure tree, `MarkInfo` with `/Marked` true, `/StructParents` | kept | removed (`structure_tree`) | removed | removed | not in the run |
| Document attachments: `EmbeddedFiles`, `/AF` | kept | removed (`embedded_files`) | removed | removed | not in the run |
| Document JavaScript (name tree, a JavaScript action of the catalog), `OpenAction` | kept | removed (`javascript`, `open_action`) | removed | removed | not in the run |
| Page labels | kept | removed (`page_labels`) | removed | removed | not in the run |
| OutputIntents | kept | removed (`output_intents`) | removed | removed | not in the run |
| Document-level XMP and Info metadata | kept, XMP and Info. Only an XMP stream that claims PDF/A is removed (`pdfa_claim`); `metadata` is recorded as well only when no Info is left beside it | removed (`metadata`, and `pdfa_claim` for a claim) | removed | removed | not in the run |
| Every other catalog entry, for example `/Lang`, `/PageMode`, `/PageLayout`, `/ViewerPreferences`, `/URI`, `/Threads`, `/PieceInfo`, a catalog action that is not JavaScript | kept | recorded in `catalog_losses` | recorded | recorded | not in the run |
| Page actions (`/AA` of a page), also with JavaScript | kept | kept with the page, not recorded; see [Not removed](#not-removed) for forms | kept with the page | kept with the page | n/v |
| Encrypted input | rejected (`INPUT_REJECTED`) | rejected | rejected | rejected | no run exists |
| Damaged input that would need repair | rejected (`INPUT_REJECTED`) | rejected | rejected | rejected | no run exists |

"No run exists" means that the text layer works on a composed run and such an input never
produces one. "Not in the run" means that the composition has already removed the feature, so
the text layer never sees it.

## Supported

A feature in this list is kept or remapped under the conditions of the table. The evidence
checks the output with an independent reader (PDFium, pikepdf) against the source page of
every occurrence: pixels, text, page size, rotation, all boxes, and the feature itself.

- **Pages.** Identity, content, and geometry of every occurrence for all operations:
  [plain pages](../tests/test_support_matrix_helpers.py),
  [geometry and hybrid pages](../tests/test_support_matrix_geometry.py), and the visible
  region of a deskew in [tests/test_deskew_visible_crop.py](../tests/test_deskew_visible_crop.py).
- **Inherited boxes in renders.** Every render in a worker (ink, recognition, page images,
  the deskew page class and foreground test, and the verification of a deskew at Apply)
  takes the page's MediaBox and CropBox as QPDF resolves them through the page tree, the
  source the plan side reads. PDFium renders, and a raster whose size differs from those
  boxes is refused (`OUTPUT_INVALID`, check `raster_size`). A page that inherits its boxes
  from `/Pages` is therefore read like a page that carries them itself, not at the US Letter
  size of PDFium's page-level getters. Evidence:
  [tests/test_inherited_boxes.py](../tests/test_inherited_boxes.py).
- **Raster size of a render.** The size is computed as PDFium and pypdfium2 compute the
  bitmap: each side of the visible region (the CropBox intersected with the MediaBox) is the
  single-precision difference of its single-precision coordinates, the sides are swapped for
  `/Rotate` 90 and 270, and each is scaled by DPI/72 and rounded up. The comparison stays
  exact, so `raster_size` refuses a render only when the resolved boxes describe another
  raster than PDFium draws. Up to 0.1.0a24 the rule took a double-precision difference, which
  was one pixel off for some boxes that do not start at 0, and such pages were refused
  although both parsers read the same boxes. The parent plans
  recognition jobs with the same rule. Evidence, which also fails when pypdfium2's or
  PDFium's sizing changes: [tests/test_raster_size_rule.py](../tests/test_raster_size_rule.py).
- **Annotations and links.** [tests/test_support_matrix_annotations.py](../tests/test_support_matrix_annotations.py),
  [tests/test_support_matrix_links.py](../tests/test_support_matrix_links.py),
  [tests/test_annotation_references.py](../tests/test_annotation_references.py),
  [tests/test_named_links.py](../tests/test_named_links.py), and for the text layer
  [tests/test_textlayer_links.py](../tests/test_textlayer_links.py) and
  [tests/test_support_matrix_textlayer.py](../tests/test_support_matrix_textlayer.py), which
  also covers the outline and the form of a composed run.
- **Outlines.** [tests/test_outline_acceptance.py](../tests/test_outline_acceptance.py) and
  [tests/test_outline_acceptance_merge.py](../tests/test_outline_acceptance_merge.py); the
  bounds are in the [architecture reference](architecture.md#plan2-accounting-and-dispatch).
- **AcroForm.** [tests/test_form_acceptance.py](../tests/test_form_acceptance.py),
  [tests/test_form_acceptance_batch.py](../tests/test_form_acceptance_batch.py), and
  [tests/test_form_verification.py](../tests/test_form_verification.py); the rules and bounds
  are in the [architecture reference](architecture.md#plan2-accounting-and-dispatch).
- **Optional content.** [tests/test_optional_content_acceptance.py](../tests/test_optional_content_acceptance.py)
  and, for deskew and the rejection at Apply,
  [tests/test_support_matrix_optional_content.py](../tests/test_support_matrix_optional_content.py);
  the rules are in the [architecture reference](architecture.md#plan2-accounting-and-dispatch).

### Deskew

A deskew is lossless: the original streams are wrapped, no pixel is resampled. It applies to
pages the classifier counts as scanned or hybrid.

- **Fitting comes before the rejection for truncation.** After the other checks have passed
  (annotations, page class, a balanced content program, certainty about the paper), the
  planner looks at where the turn would move the foreground it detects in a render of the
  page. If that would leave the visible region by more than a tolerance of 2 pt, the page is
  scaled down uniformly about the CropBox center. The default `min_fit_scale` of 0.95
  allows a 5 % reduction. The hard range is [0.90, 1] with up to four decimals, and 1
  permits pure rotation only. A page that needs a lower scale is rejected with `truncation`.
  Without fitting, `plan/4` and `manifest/4` remain unchanged. A fitted batch records
  `deskew_scale` on every occurrence and `scale` on every deskew record. Scales from 0.98
  use `plan/5` and `manifest/5`. Any smaller scale selects `plan/6` and `manifest/6`.
  The [edge-to-edge A4 tests](../tests/test_deskew_fit_floor.py) cover both outcomes
  at the default floor, acceptance at 2.2 degrees and rejection at 3 degrees.
- **Two codes reject a deskew.** `DESKEW_REJECTED` carries a reason: `annotations` (any
  nonempty `/Annots`), `truncation`, `page_class`, `unbalanced`, or `uncertain_paper`.
  Planning reports every rejected occurrence at once in a structured list; Apply of a stored
  plan stops at the first one, without the list. A page with form widgets is rejected earlier
  by the form check with `UNSUPPORTED_FEATURE`; the message names the page, and there is no
  list. A consumer that retries without the `~DEG` suffix has to handle both codes
  ([CLI guide](cli.md#split-and-merge)).

The matrix tests read a deskewed page three times without using what the run recorded about
it: its content streams and images are stored unchanged, its wrapper is one matrix that turns
by the requested angle and one restore, and the main axis of its rendered ink turned by that
angle. Where the pivot of the turn lies is the subject of the deskew tests, not of the matrix
tests, and the matrix tests use pages that need no fit.

## Removed with a record

`features.json` (`feature-report/5`) records a removal per output file and contributing
input, for the features below and for nothing else. Tagging that sits only on a page
(`/StructParents`) is recorded for the outputs that hold that page. Evidence:
[tests/test_support_matrix_removed.py](../tests/test_support_matrix_removed.py),
[tests/test_feature_removal.py](../tests/test_feature_removal.py),
[tests/test_feature_removal_resume.py](../tests/test_feature_removal_resume.py), and
[tests/test_page_labels_output_intents.py](../tests/test_page_labels_output_intents.py).

| Recorded name | What was removed |
| --- | --- |
| `structure_tree` | Structure tree, `MarkInfo` with `/Marked` true, and the `/StructParents` entries of pages and annotations |
| `embedded_files` | Document attachments and `/AF` |
| `javascript`, `open_action` | The JavaScript name tree and a catalog action (`/AA`) or open action whose own type is JavaScript; any open action |
| `named_destinations` | The name tree or legacy `/Dests` after its links were rewritten |
| `dead_links` | Links whose target page is not in the output, with the output pages they were on. A form action on such a link goes with it and is not recorded again as `form_actions` |
| `outlines`, `outline_items` | `outlines`: an unreadable outline as a whole. `outline_items`: entries that lost their target, whose action was dropped, or whose named destination could not be resolved within the bounds (they stay as titles), and a merged outline over the entry bound as a whole |
| `optional_content_configs` | Alternate optional content configurations |
| `form_actions`, `form_fields` | `form_actions`: widget actions other than a GoTo inside the output, the calculation order, and page and annotation actions that address form fields, also when the output keeps no field of that input. `form_fields`: fields without a widget in the output |
| `page_labels`, `output_intents` | Page labels and a nonempty OutputIntents array (owner decision 2026-10-28) |
| `metadata`, `pdfa_claim` | `pdfa_claim`: a document-level XMP stream that claims PDF/A, also on rotation only. `metadata`: no document-level XMP and no Info is left; a composition records it for any such metadata, rotation only when the removed claim was the only one |

### Catalog losses

A composition creates one catalog for the output. Source documents may specify different
languages, viewer settings, and base URIs. Applying one source's settings to the whole output
could change how another source's pages are read. The chosen approach
keeps the existing PDF transformation and makes the loss visible at the source/output boundary.

`iceshelf-capture inspect --features` emits `features/4`. Its `catalog.kinds` lists each observed
setting once in alphabetical order. The fixed names are `language` (`/Lang`),
`page_layout` (`/PageLayout`), `page_mode` (`/PageMode`), `viewer_preferences`
(`/ViewerPreferences`), and `uri_base` (`/URI` with a `/Base`).
A relative link keeps its original URI. Removing its document base can change where the
viewer sends the reader, so consumers can present `uri_base` separately.

`unknown_entries` counts other top-level entries outside the structural and specialized
features above, for example `/Threads`, `/Extensions`, or `/PieceInfo`. Each additional
unclassified `/Names` subtree counts once. An empty or unrecognized `/Names` container
counts once, as does a catalog `/AA` with any non-JavaScript action. Empty output intents,
an empty outline, and unmarked `/MarkInfo` also count. The report contains neither
input-defined key names nor their values.

For every plan/2–5 output, `feature-report/5.catalog_losses` lists each contributing
source with nonempty catalog evidence once, with its zero-based `input_index`,
`output_file`, `kinds`, and `unknown_entries`. Copies in that output share the same
warning. A source contributing no page produces no warning there. Rotation alone preserves
the catalog settings and emits an empty list. For rotation, a fresh worker compares the
values of the five named settings by digest. The digest stays within the worker protocol.
An unverifiable value (a stream, depth over 32 or more than 4096 nodes across settings)
blocks that rotation with `OUTPUT_INVALID`. For composition, the worker verifies that the
catalog entries are absent before completion. Earlier reports (/1–4) remain readable and contain no catalog evidence.
See the [operation matrix tests](../tests/test_support_matrix_removed.py) and the
[multi-source and privacy checks](../tests/test_catalog_losses.py).

### Not removed

Removing document JavaScript is no sanitization. Apart from `/StructParents` and dead links,
what a page itself carries stays with the page in every operation and is not recorded: a
page action (`/AA`), also one that runs JavaScript, the URI action of a link, a file that a
FileAttachment annotation embeds, and XMP that a page or an annotation carries
([tests/test_support_matrix_removed.py](../tests/test_support_matrix_removed.py),
[tests/test_support_matrix_annotations.py](../tests/test_support_matrix_annotations.py)).
One case differs: in a document with a form, page triggers and annotation actions that
address its fields are removed and recorded as `form_actions`
([tests/test_form_stale.py](../tests/test_form_stale.py)).

An output never holds a catalog besides its own. If a page brings the catalog of the source
along, for example through a private key of an annotation, the call is refused (see
[Rejected](#rejected)). A reference to only a part of it, such as a name tree or the open
action, stays with the page.

## Rejected

The rejections of this table are checked before a run directory exists, except for the one
marked in it, and leave the original unchanged. Evidence for every operation:
[tests/test_support_matrix_rejected.py](../tests/test_support_matrix_rejected.py) and
[tests/test_feature_policy.py](../tests/test_feature_policy.py).

| Input | Rejected for | Checked at | Code |
| --- | --- | --- | --- |
| Digital signature | every operation, also rotation only | planning and Apply | `UNSUPPORTED_FEATURE` |
| Portfolio | every operation, also rotation only | planning and Apply | `UNSUPPORTED_FEATURE` |
| XFA | every operation except rotation only | planning and Apply | `UNSUPPORTED_FEATURE` |
| Malformed, ambiguous, or oversized forms and optional content in a source; annotation references to something outside the output; the form splits, repetitions, and merges named in the table | the plan that would need them | planning and Apply | `UNSUPPORTED_FEATURE` |
| An output that combines kept layers of inputs whose default configurations differ in `/Intent` or `/ListMode` | that output | Apply only; the plan is accepted | `UNSUPPORTED_FEATURE` |
| Form widget on a deskewed page | the plan | planning and Apply | `UNSUPPORTED_FEATURE` |
| Annotation on a deskewed page; a page class that cannot be deskewed; foreground that cannot fit at the configured floor | the deskew of that page | planning (all occurrences listed) and Apply (the first one) | `DESKEW_REJECTED` |
| A page that refers to the document catalog of its source | every operation except rotation only | Apply, when the output is checked; a run directory exists, but no output is published | `OUTPUT_INVALID`, check `stray_objects` |
| Encrypted input, and input the parser cannot read without repair | every operation and inspection | inventory, so before any other check; a page image, which has no inventory, when the worker reads the page's boxes | `INPUT_REJECTED` |
| A page whose `/Contents` is not a stream or an array of streams, a page box that is not four finite numbers, a `/UserUnit` that is not a positive number, or a page tree `/Parent` that is not a dictionary and that the lookup of a page box, `/UserUnit`, or `/Rotate` reaches because no node below it has the entry | every operation and inspection; a page image only for the `/MediaBox` and `/CropBox` of its page | inventory; a page image when the worker reads the page's boxes | `INPUT_REJECTED` |

A source that cannot be opened at all is not a rejection of this kind: the `OSError` keeps its
type, and `error_report` classifies it as `IO_ERROR` with the action `operator`.

## Not verified

Nothing in this list is promised. It is listed so that the gap is visible.

- Inputs that were never probed: real CMS signatures and incrementally updated signed files
  (the tests use synthetic signature evidence), Popup, Redact, 3D, and RichMedia annotations,
  linearized files, JBIG2 and CCITT images, dynamic XFA rendering, and PDF 2.0.
- The text layer over a run with optional content or with a page action (n/v in the table).
- A deskew that needs a fit, in the matrix tests: the fit has its own tests, and the matrix
  tests use pages that need none.
- Merged forms that are acceptable alone and exceed the form bounds together: by the code this
  raises a pydantic `ValidationError` that `error_report` classifies as `SCHEMA_INVALID`, not
  `UNSUPPORTED_FEATURE`. Read from the source, not reproduced.
- A real form from the pilot: every form result here comes from synthetic fixtures. The pilot
  sample needs owner-approved local documents and is NOT_RUN.

## What a consumer receives

- Pass every exception to `error_report`; do not rely on `CaptureError` alone. A refusal by
  the feature checks is a `CaptureError` with `UNSUPPORTED_FEATURE`, `DESKEW_REJECTED`, or
  `INPUT_REJECTED` and the action `correct`. A schema validation (`SCHEMA_INVALID`) and a file
  system failure (`IO_ERROR`) keep their exception types. The codes are stable
  ([error catalogue](consumer-contract.md#error-codes)); a message usually names the feature
  and is not stable. `iceshelf-capture --error-format json` prints the same report. Evidence through the
  public surface: [tests/test_support_matrix_rejected.py](../tests/test_support_matrix_rejected.py),
  [tests/test_error_codes_api.py](../tests/test_error_codes_api.py), and the reference
  consumer in [tests/test_neutral_consumer.py](../tests/test_neutral_consumer.py).
- A recorded removal is in the run's `features.json`, which belongs to the receipt of the
  run. Its catalog warnings identify exactly the contributing input and output.
- How Iceshelf presents feature reports and form rejections is up to
  Iceshelf.

## Signed originals

A signed input is rejected on every path that would rewrite it, so no derivative exists that
could carry a stale signature. The original stays byte-identical and keeps whatever validity
it has; Capture does not verify signatures.

## PDF/A

Capture writes normal PDF only. It has no PDF/A output profile, no PDF/A generation, and no
PDF/A validator, and it makes no PDF/A or archival-compliance claim for an output. A host or
archive that needs PDF/A converts and validates on its own side after Capture's output is
published. #19c is not planned (owner decision 2026-12-02,
[ADR 0004](decisions/0004-pilot-operating-profile.md#no-pdfa-output-19c-2026-12-02)).

A changed derivative cannot inherit the original's conformance claim. Every output therefore
drops a PDF/A claim that its source carries in document-level XMP, rotation only included, and
the run records the removal as `pdfa_claim` ([Removed with a record](#removed-with-a-record)).
The original keeps its claim, because it is never changed.

## Maintenance

A new row or a changed cell needs a test that checks the output independently, and a cell
without one belongs under [Not verified](#not-verified). The operations and the page checks
of the matrix tests are defined once in
[tests/support_matrix_helpers.py](../tests/support_matrix_helpers.py). Tests show what happens
in the cases they take; a statement about a phase, a code, or what is recorded has to be
compared with the code path as well, as the reviews of this page showed.
