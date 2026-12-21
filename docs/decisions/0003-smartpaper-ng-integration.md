# ADR 0003: Integrate with SmartPaper NG as a pinned wheel behind a scan lane

Status: accepted, 2026-10-23 (owner decisions in the S2c session). Issue: #14. SmartPaper NG
records its side in an adapter ADR of its own repository.

SmartPaper NG is the first consumer. ADR 0001 keeps this core free of SmartPaper, FastAPI, and
asyncpg; ADR 0002 requires strict isolation before untrusted uploads. The integration must
reuse SmartPaper's tenants, storage, and PostgreSQL job queue, without a second DMS, queue, or
auth system, and must not let a lost job lease publish results.

Decisions:

1. **Responsibilities.** This repository owns the processing contracts (`inventory/1`,
   `plan/1`–`plan/4`, manifests, `completion/1`), the isolated workers, and the CLI. It knows no
   tenants, database, or storage. SmartPaper NG owns tenants and RLS, document storage, the job
   lifecycle, permissions, publication of artifacts, and deployment. The adapter lives entirely
   in SmartPaper NG (`backend/app/capture/`) and calls only `smartpaper_capture.core`
   (`inspect_pdf`, `apply_plan`) and `smartpaper_capture.batch_execution.apply_batch_plan`.
2. **Package handoff: vendored, hash-pinned wheel.** SmartPaper NG commits a wheel built from a
   merged `main` commit of this repository under `backend/vendor/` and references it as a path
   dependency; `uv.lock` pins its SHA-256. No build-time credentials are needed. The wheel is
   built reproducibly (`SOURCE_DATE_EPOCH` = commit time). The first pin is `main@2731f3a`,
   wheel `smartpaper_capture-0.1.0a1-py3-none-any.whl`, SHA-256
   `2dfcb4f6ecd576ffe5e9d1d73bc3d9b2e94916de233b3bdb422114313eaf67d0`. An update is a new
   SmartPaper NG change that replaces the wheel, re-locks, and records commit and hash.
   Incompatible contract changes follow the versioning rules here first.
3. **Scan lane.** Native capture work runs only in a separate scan-worker service built from a
   dedicated image stage (bubblewrap, libseccomp) with the container settings in
   [deployment-isolation](../deployment-isolation.md). Default workers never claim scan-lane
   job types; the scan worker claims only them and runs no schedulers. Production uses strict
   isolation only; `limits-only` remains for trusted local input and tests.
4. **Short transactions and fencing.** Isolated processing runs on a verified copy of the
   original bytes with no open database transaction. Publication is a short transaction that
   first proves job ownership with SmartPaper's existing `job_still_owned` (`FOR SHARE`); after a
   lost lease nothing is published.
5. **Tenant-bound artifacts.** Results are stored as immutable, tenant-scoped artifact rows
   (FORCE RLS, application role `SELECT`/`INSERT` only) with blobs in the tenant's storage.
   A publication key (`inventory:<hash>`, `apply:<plan_digest>`) makes repeated execution
   idempotent. No query reveals whether another tenant holds a hash.
6. **Off by default.** SmartPaper NG ships the lane disabled (`CAPTURE_ENABLED` off, no
   scan-worker service started). Activation, the host AppArmor profile, and rollout are
   explicit owner steps.

Consequences of the vendored wheel:

> The bounds below record the original integration decision, not the current wheel metadata.
> Current Capture wheels require Pillow >=13,<14; see `pyproject.toml` for current bounds.

- **Updates are manual.** Dependabot does not update a path dependency. Every fix here reaches
  SmartPaper NG only through the update procedure below.
- **This package's version bounds apply to all of SmartPaper NG.** `pikepdf>=9.5,<11`,
  `pillow>=12,<14`, `pydantic>=2.10,<3`, `pypdfium2>=5.14,<5.16`, `typer>=0.15,<1`, and
  `zxing-cpp>=3.1,<4` constrain the one SmartPaper NG lock, so they bind the API and default
  worker images too, not only the scan worker. A SmartPaper NG Dependabot bump across one of
  these bounds cannot resolve until a new wheel widens the bound here. Since 0.1.0a20 the
  pypdfium2 bound follows the measured versions in
  [Runtime compatibility](../compatibility.md); 0.1.0a19 and earlier declared `<6` but fail ink
  and text-zone evidence with the pypdfium2 5.15 wheels (#185), so a wheel before 0.1.0a20 needs
  pypdfium2 5.14.
- **The main image grows.** pikepdf (with qpdf) and zxing-cpp are installed in every
  SmartPaper NG backend image; only the scan-worker stage adds bubblewrap and libseccomp.
  Native parsing still runs only in the scan lane under strict isolation.

> **Historical note (2026-12-14):** The wheel update procedure below records the historical state
> of 2026-10-23 (including the host's former `integration` branch and separate promotion to `dev`)
> and is superseded by [the rollout runbook](../rollout.md#1-rollout-of-a-new-capture-wheel) as
> the one current hand-over flow.

Wheel update procedure:

1. Change and merge here; bump `version` in `pyproject.toml` whenever behaviour or a contract
   changes (SmartPaper NG binds inventory publication keys to the version), and widen a
   dependency bound only after the full suite passes against the new upper version.
2. Run [the shared build script](../../scripts/build-handoff-wheel.sh) from this repository,
   passing the selected merged commit and an existing output directory. It exports the exact
   tree twice, pins Hatchling 1.33.0, sets `SOURCE_DATE_EPOCH` to the commit time, compares the
   wheel bytes and prints the SHA-256. Both repositories consume this result. Record the commit,
   package version and digest together. An existing wheel at the requested path is an error.
   For example, `scripts/build-handoff-wheel.sh 8271061 /tmp/new-wheel-dir` reproduces the
   0.1.0a21 handoff.
3. In SmartPaper NG, replace `backend/vendor/` with the new wheel, run `uv lock` for that package
   only, and record commit and hash in its adapter ADR.
4. Run the SmartPaper NG backend suite, the scan-worker image build, and the strict smoke; open
   one PR against NG's `integration` with the commit and wheel hash. The separate promotion to
   `dev` follows NG's release procedure.

Further consequences: result PDFs are not byte-reproducible across runs (fresh PDF `/ID`), so
SmartPaper reconciles a repeated publication by its key and names rather than by PDF hashes;
`COMPLETE` and the manifest still bind every published hash. REST/upload (#15) and the
`local_only` guarantee across downstream jobs (#16) build on this lane.

Amendment 2026-10-23 (S2d, #15): decision 1's adapter surface grows by the PDF-free planning
functions exported from `core` (`plan_from_inventory`, `batch_plan_from_inventories`,
`parse_plan`, `parse_layout`, `check_plan`, `plan_source_hashes`) once a wheel that contains
them is pinned. They let the SmartPaper NG API process build and check plans from published
inventories without native PDF work. A plan digest is recomputable by anyone, so a submitted
plan is accepted only after `check_plan` against the worker-published inventories of its
sources. plan/4 deskew angles cannot be proven from inventories: building a plan/4 stays in
the scan lane, and the isolated Apply repeats the deskew rejection for every submitted plan/4.
Responsibilities, the handoff, and the lane are unchanged.

Amendment 2026-10-27 (#71, owner decision): deskew fits instead of rejecting scans whose
foreground reaches the sheet edge. Compose rotates and uniformly scales a page down about the
CropBox center, at most to `MIN_FIT_SCALE` 0.98 (2 % smaller), so the foreground stays inside
the CropBox within `CROP_TOLERANCE_PT`; the page size stays, nothing is clipped or enlarged,
and the single `cm` wrapper stays lossless. A page that would need less than 0.98 is rejected
with the existing truncation reason. The scale is a new, versioned contract element: `plan/5`
(`plan/4` plus a per-occurrence `deskew_scale`, bounded to [0.98, 1] at four decimals) and
`manifest/5` (the deskew record plus `scale`). Compose emits `plan/5` only when an occurrence
needs a scale below 1; otherwise it stays byte-identical `plan/4`/`manifest/4`. Consumers that
pin the wheel must accept `plan/5` and `manifest/5` before they pin a version that can emit
them (0.1.0a7); text-layer schemas are unchanged. A rejected layout/2 raises
`DeskewRejectedError` (a `CaptureError`, exported from `core`) listing every rejected page as
`RejectedDeskew(reference, output_index, page_index, reason)` with the codes `page_class`,
`unbalanced`, `uncertain_paper`, `truncation`, so SmartPaper NG can drop the deskew only on
those pages and plan again. Details: [architecture](../architecture.md#fit-instead-of-reject-71).

Amendment 2026-12-21 (#49, owner decision). The host can set `min_fit_scale` at Compose.
The default changes from 0.98 to 0.95 so a scan with edge shadows and about 2 degrees of
skew can be straightened. The implementation uses a hard range of [0.90, 1] at up to four
decimals. The proposed lower endpoint 0.90 awaits owner confirmation. A value of 1 allows
pure rotation only. The existing foreground test, CropBox pivot, lossless wrapper and
`truncation` rejection at the selected floor remain in force.

A scale below 0.98 violates the original bounds, so it requires `plan/6` and `manifest/6`.
Hosts must accept both versions before upgrading. Smaller reductions still use `plan/5` and
`manifest/5`, and pure rotation keeps `plan/4` and `manifest/4`. Only the chosen scale is
bound in each fitted occurrence. Apply verifies that scale independently of the host setting.

Amendment (#159, fail-closed deskew annotations): nonzero deskew now rejects every nonempty
or malformed `/Annots` before classification or fitting, regardless of annotation subtype;
only an absent key or an empty array passes. Page-stream wrappers do not transform annotation
rectangles or appearances, so preserving an annotation would misalign its hit area and visible
marker. No annotation transformation is introduced. The existing earlier form-widget gate
remains, and non-deskewed pages retain their annotation support. The structured
`DeskewRejectedError` gains reason `annotations`; its shape and CLI exit codes are unchanged,
as are plan/5 and manifest/5. Fresh verification independently rejects annotated deskew sources
with `OUTPUT_INVALID`. **Before its next wheel update, SmartPaper NG's per-page fallback must
recognize `annotations` and remove only the rejected occurrences' deskew suffixes**, preserving
rotation, copy markers, and all other occurrences, before composing again. This amendment does
not authorize a wheel publication, deployment, or activation.
