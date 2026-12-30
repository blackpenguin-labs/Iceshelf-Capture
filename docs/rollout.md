# Capture rollout and rollback runbook

Status: current, for package `0.2.0a5`.
This runbook covers the Capture-owned side of rolling out a new wheel into a host application,
rolling back to the previous wheel, recording a Capture release, and pointing operators to known
limits and the human review path.

**Ownership boundary.** Capture owns the reproducible wheel build, its processing and artifact
contracts, its isolated workers, and its own `readiness/1` gate
([ADR 0003](decisions/0003-smartpaper-ng-integration.md),
[consumer contract](consumer-contract.md#responsibilities)). The host application (Iceshelf
or another consumer) owns vendoring the wheel, its lockfile and container images, queue and lease
health, policy availability, publication into its own store, and deployment activation.

**No automatic production deployment or package publication.** Neither automatic rollout, nor
automatic production deployment, nor package index upload is part of Capture's release process.
The package is licensed under Apache-2.0 and is not uploaded to any index
([ADR 0006](decisions/0006-public-release-as-iceshelf-capture.md)). Every wheel
handover, host vendoring PR, activation (`CAPTURE_ENABLED`), and promotion to production requires
an explicit owner-authorized step ([ADR 0003](decisions/0003-smartpaper-ng-integration.md),
[ADR 0004](decisions/0004-pilot-operating-profile.md)).

## 1. Rollout of a new Capture wheel

### Crossing the rename

`0.2.0a1` is the first wheel under the names of
[ADR 0006](decisions/0006-public-release-as-iceshelf-capture.md) (decision 2); earlier wheels
carry the old names recorded there. A host that moves from a `0.1.x` wheel to `0.2.0a1` or later,
or rolls back across it, changes its dependency name, its imports of the package, the command it
calls, and the prefix of the environment variables it sets in the same host revision. There is no
compatibility shim. A host that loads the AppArmor profile from `deploy/container/` loads it under
its new name `iceshelf-capture-worker` and refers to that name in its container settings
([deployment isolation](deployment-isolation.md#required-settings)). Persisted names do not change
(ADR 0006, decision 2): run directories, intake stores, spools, and output PDFs written on either
side keep the names the other side reads, and the
[compatibility matrix](#compatibility-matrix-after-reinstalling-an-older-wheel) still applies.
Two probe files that a hard exit can leave behind do change their names, because nothing reads
them back: `.spcap-readiness-<random>` in the directories passed to `readiness` is now
`.iceshelf-capture-readiness-<random>`, and `.spcap-promote-check-<hex>` in the promoter's
staging, spool, and quarantine directories is now `.iceshelf-capture-promote-check-<hex>`. A
host that deletes such leftovers by name matches both prefixes while wheels on both sides of the
rename have run.

`0.2.0a2` keeps every name and schema of `0.2.0a1` and changes only the scanner hand-over of the
promoter: a non-regular entry that the hand-over finds, also one on a reused inode number, goes
back to staging instead of stopping the promoter (#1, #9); recovery hashes only regular files and checks the bytes of an
interrupted hand-over that has no manifest yet (#9); and interrupted promotion recovery stops on
invalid recovery entries and verifies file identity and contents before it writes a terminal
receipt (#16, #22). A host that crosses from `0.2.0a1` needs no adapter change. The promotion
receipt stays `promote-receipt/2`, so the [rollback matrix](#compatibility-matrix-after-reinstalling-an-older-wheel)
row for the promoter applies unchanged.

### Deskew fitting in 0.2.0a3

Compose now accepts `min_fit_scale` and defaults to 0.95. A scale below 0.98 emits
`plan/6` and `manifest/6`. Update readers before moving the pin. A rollback to 0.2.0a2
cannot read those runs. See the [consumer migration note](consumer-contract.md#deskew-fitting-in-020a3).

### Changes in 0.2.0a4

`0.2.0a4` keeps every supported name, schema, and error code of `0.2.0a3`. A host needs no
adapter change, but its lockfile must satisfy the new floors. What a host can notice:

- **Dependency floors** (#58): pikepdf 10.10, pydantic 2.12, typer 0.19, and zxing-cpp 3.1.1
  ([runtime compatibility](compatibility.md#supported-window)).
- **Refused input:** a PDF whose page entries have the wrong type is `INPUT_REJECTED`
  ([PDF support](pdf-support.md)); the promoter quarantines it and continues. Most of these files
  were a `WORKER_CRASH` before, but `0.2.0a3` accepted a few of the values, for example a
  `/UserUnit` of `true`.
- **Accepted input:** some odd catalog entries, for example a `/Names` entry that is a stream, no
  longer end the inspection in `WORKER_CRASH`.
- **Resume** (#56): `apply --resume` refuses every run that `status` reports as `blocked` and does
  not change its directory. The code is `RUN_BLOCKED` unless another check refuses the request
  first, for example `RESUME_MISMATCH` for a run with another identity.
- **Runs that `0.2.0a3` started and did not finish:** as after every version change, `0.2.0a4`
  does not resume them, also when `status` reports `resumable`. The code is `RESUME_MISMATCH`
  unless another check refuses the request first. Finish them with the old wheel, or start a
  new run in a new directory.
- **Resource limits** (#57): under strict isolation a worker that `SIGXCPU` (CPU time) or `SIGXFSZ`
  (file size) stops is `RESOURCE_LIMIT` instead of `WORKER_CRASH`, as in `limits-only`. A worker
  that ends with `SIGKILL` stays a `WORKER_CRASH`.
- **Page image coordinates** (#53): `image_to_page_points` and `normalized_to_page_points` are now
  part of the supported surface ([consumer contract](consumer-contract.md#page-image-coordinates)).
  Every wheel since `0.2.0a1` already contains them.
- **Sandbox:** the seccomp filter also denies `open_tree_attr`. The container profiles in
  `deploy/container/` do not change.

### Changes in 0.2.0a5

`0.2.0a5` keeps the supported names and artifact schema versions of `0.2.0a4` and adds one error
code. Before it moves the pin, a host should map `OCR_UNAVAILABLE` and check strict models of its
own against the new optional fields. What a host can notice:

- **New error code** (#76): text recognition that is not usable on the host is `OCR_UNAVAILABLE`
  with the action `operator`. Missing language data, a missing glyphless font, and an engine that
  does not start were `INPUT_REJECTED` before, which blamed the document; a missing engine library
  was `WORKER_CRASH` ([consumer contract](consumer-contract.md#error-codes)).
- **Orientation comparison** (#85): with the profile option `geometry.ocr_comparison`, a page that
  the profile reads with OCR anyway and whose orientation Tesseract leaves uncertain can be read in
  the possible directions and is decided when one reading is clearly better; otherwise it stays
  uncertain. The option is off unless the profile names it, and profiles without it keep their
  digest. `0.2.0a4` rejects such a profile, its observations, and text-layer plans made with it, so
  a rollback also goes back to a profile without the option ([consumer
  contract](consumer-contract.md#orientation-comparison-in-020a5)).
- **Text layers** (#72, #73): new skip reasons and the field `ocr_truncated`; a few plans that an
  earlier version made and that were not applied yet are `PLAN_STALE` ([consumer
  contract](consumer-contract.md#text-layers-in-020a5)). `0.2.0a4` cannot verify a completed run
  that contains one of them, see the [rollback
  matrix](#compatibility-matrix-after-reinstalling-an-older-wheel).
- **Blank pages** (#61): a page is no longer dropped as blank when its text recognition ended
  incomplete, or when its text source, a text line, or a zone has a review reason. An uncertain
  orientation or skew alone does not keep it.
- **Recognition store** (#64, #74): the first run after the upgrade recognizes every page again,
  because the key has a new revision that covers the code reader. A damaged entry no longer makes
  the run fail: it stays in the store, and its page is recognized again.
- **Status** (#77): while `run_status` can see that a writer is active, it answers `complete` or
  `resumable` instead of `blocked`. With the reason `writer_active` the answer is not verified: the
  state could not be read reliably, so ask again when the writer is done. It cannot always see the
  writer, for example on a file system without open file description locks; then `blocked` remains
  possible ([CLI guide](cli.md#status-and-resume)).
- **Stop signals** (#66): after `SIGTERM` a command removes its private staging directory and exits
  with code 143. When `propose` writes a layout file as well, it publishes both files or neither, so
  check both before a new attempt. `promote`, `ingest`, `mail-receive`, `escl-pull`, and
  `escl-queue` handle the signal themselves.
- **eSCL pull** (#67, #84): a pull that a stop signal ends before the hand-over is reported as
  `failed` with the name of the signal. A hand-over that has already started is finished and
  reported as what it became. The error says when a scan job may remain on the device.
- **Scan queue** (#60): when an entry that is not a file blocks the result name, `escl-queue` keeps
  the request. Do not submit it a second time: once the name is free, a request without a running
  marker is processed, and one with a marker is not scanned again but gets the result `failed` with
  the code `interrupted`.
- **Outputs** (#62, #63, #65, #79): a repeated page has annotations of its own, and a lost outline
  target is recorded as `outline_items`. A form action on a removed link is part of `dead_links` and
  no longer fails Apply. An output that carries the catalog of its source is `OUTPUT_INVALID` with
  the check `stray_objects`; only the in-place rotation of a `plan/1` does not have this check.
- **Feature reports** (#75): a `feature-report/5` that lacks a field the writer always emits is
  refused.
- **Dependencies** (#68): `packaging>=24` is now declared. It was already installed through pikepdf.
- **Runs that `0.2.0a4` started and did not finish:** as after every version change, `0.2.0a5` does
  not resume them. Finish them with the old wheel, or start a new run in a new directory.

### Before building the handover wheel

Hand-over order: **version bump -> merged Capture `main` commit -> reproducible wheel build ->
recorded SHA-256 digest -> host pin PR against the host's `main` -> separate acceptance on each
side** (Capture's commit is accepted on Capture's `main` before building the wheel; the host's
vendoring PR is reviewed and accepted separately on the host's `main`).

1. Bump `version` in `pyproject.toml` whenever runtime behavior or a contract changes before
   building the wheel: Iceshelf binds inventory publication keys to the Capture version
   ([ADR 0003](decisions/0003-smartpaper-ng-integration.md)). Add the section
   "Changes in `<version>`" above in the same pull request; the
   [release](#publish-the-release-owner) uses it as its text.
2. Merge to Capture's `main` and select the merged `main` commit whose required CI checks
   (`scope`, `fast`, `core`, `isolation-preflight`, `docs`, and `Secret scan (gitleaks)`) passed
   as a code/release run (`scope` output `code=true`, with `core-tests`, `core-checks`,
   and `core-floors` executed rather than skipped; see [CI checks and evidence](../CONTRIBUTING.md#ci-checks-and-evidence)).
3. Confirm that any widened runtime dependency range has strict-suite evidence recorded in
   [runtime compatibility](compatibility.md#measured-combinations) and that
   [license and dependency inventory](native-licenses.md) matches `uv.lock`
   ([tests/test_license_inventory.py](../tests/test_license_inventory.py)).
4. Before moving the wheel pin in a host that may have active jobs, follow the
   [recovery fencing steps](recovery.md#a-run-directory-without-a-journal) (pause dispatch and
   reacquisition, drain or stop and fence every active host and Capture writer, hold the host's
   exclusive job lease, and check the stored plan, original, `iceshelf-capture status`, and host publication
   records) before finishing or explicitly abandoning any `resumable` run on the currently
   installed wheel ([recovery](recovery.md#upgrade), [rollback procedure](#rollback-procedure)).
   Check that no promoter/eSCL `.promoting.json` receipt is pending if crossing a receipt schema
   change ([CLI guide: scanner promoter](cli.md#scanner-promoter)).

### Build the reproducible handover wheel (Capture-owned)

Run [scripts/build-handoff-wheel.sh](../scripts/build-handoff-wheel.sh) from a checkout of this
repository, passing the merged `main` commit and an existing output directory:

```bash
scripts/build-handoff-wheel.sh <COMMIT> <EXISTING_OUTPUT_DIRECTORY>
```

What the script enforces:

- Resolves `<COMMIT>^{commit}` and sets `SOURCE_DATE_EPOCH` to the commit's Unix timestamp (`%ct`).
- Takes the build backend, `hatchling==1.33.0` and all that it needs, from
  [scripts/build-backend.txt](../scripts/build-backend.txt) of `<COMMIT>`, each package with its
  hash; a package that is missing there or has another hash ends the build. For a commit from
  before this file existed, the script uses the file of the checkout and prints a warning.
- Builds with Python 3.12.13 from uv. The named uv version is 0.12.23; with another one the script
  prints a warning, and the comparison below shows whether the bytes are the same.
- Exports the exact Git tree with `git archive`, builds the wheel twice in clean temporary
  directories via `uv build --wheel`, verifies that both runs produce a single wheel with the same
  file name, and fails unless `cmp` proves both wheels are byte-identical.
- Publishes the wheel exclusively via hard link (`ln -T`), so an existing wheel at the target path
  is an error, and prints `sha256sum` on stdout.

The resulting pure-Python wheel (`iceshelf_capture-<version>-py3-none-any.whl`) contains only
`iceshelf_capture/*.py` and `iceshelf_capture-<version>.dist-info/` (`METADATA`, `WHEEL`,
`entry_points.txt`, `licenses/LICENSE`, `licenses/NOTICE`, `RECORD`). It bundles no third-party Python packages,
native libraries, fonts, or OCR language models
([license inventory](native-licenses.md#handover-wheel-and-dependency-delivery)).

Compare the SHA-256 with the summary of the CI job `handoff-wheel` for the same commit on `main`.
The job runs the same script with the versions named above and keeps no wheel. If the two digests
differ, do not hand the wheel over: build again with the named versions, and if the difference
stays, find its cause first.

Record the source commit, package version, wheel file name, and SHA-256 together in the
[release record](#3-release-record-template-capture-side).

### Publish the release (owner)

Every version that is handed to a host gets a tag and a GitHub release, so that a user can read
what changed and download the same wheel. Only the owner publishes, or an agent on the owner's
instruction for this version and commit
([ADR 0006](decisions/0006-public-release-as-iceshelf-capture.md), decision 3). If the version
fixes a vulnerability that is not public yet, the release waits for the owner's disclosure date
and is published together with the advisory ([security policy](../SECURITY.md)); until then the
section "Changes in `<version>`" and its pull request do not mention it.

1. **Commit.** The tag `v<version>` names the source commit of the wheel, not the tip of `main`:
   `main` can hold later changes under the same version.
2. **Text.** Copy the section "Changes in `<version>`" of this document as it is at the source
   commit. Turn its relative links into links to the files at the tag, and join wrapped lines. Add
   the source commit, the file name, and the SHA-256 of the wheel. Save it as `notes.md`.
3. **Files.** Attach the wheel that `scripts/build-handoff-wheel.sh` built, after its SHA-256
   matched the CI job `handoff-wheel`. Never attach a second build with another digest.

The tag must not exist yet, because `gh release create` ignores `--target` for an existing tag. The
first command must print nothing; if it prints a tag, stop and find out where it came from.

```bash
git ls-remote --tags https://github.com/blackpenguin-labs/iceshelf-capture v<version>
gh release create v<version> <OUTPUT_DIRECTORY>/iceshelf_capture-<version>-py3-none-any.whl \
  --repo blackpenguin-labs/iceshelf-capture --target <SOURCE_COMMIT> --prerelease \
  --title v<version> --notes-file notes.md
```

`--prerelease` stays while the software is in alpha. Afterwards, read back that the tag names the
source commit, download the wheel from the release, and compare its SHA-256. A published tag is
never moved and a published wheel never replaced; a mistake in them needs a new version. The text
may be corrected. GitHub enforces this only while release immutability is on in the repository
settings (an owner step), and only for releases published after that.

### Check imports and host-side vendoring (host-owned)

1. **Static import check.** With the candidate wheel's Python interpreter and the host's exact
   source checkout, run [scripts/check_consumer_imports.py](../scripts/check_consumer_imports.py):

   ```bash
   python -I <capture-repo>/scripts/check_consumer_imports.py <host-source-dir>
   ```

   This verifies offline that the host imports only names listed in the
   [supported Python imports](consumer-contract.md#supported-python-imports) and that every used
   symbol exists in the candidate wheel. If the host still calls an older internal symbol or adds
   a dependency on a newly introduced symbol (for example `inspect_features` in `0.1.0a22` or
   `check_readiness` in `0.1.0a26`), align the host adapter in the same host PR.
2. **Wheel smoke checks (optional standalone verification outside the source tree).** In a fresh
   virtual environment with the built wheel installed, run the three checks documented in
   [checking an installed wheel](consumer-contract.md#checking-an-installed-wheel):
   [examples/native_smoke.py](../examples/native_smoke.py),
   [examples/neutral_consumer.py](../examples/neutral_consumer.py), and
   [examples/error_report_smoke.py](../examples/error_report_smoke.py).
3. **Host vendoring and image build (host-owned).** Under the vendored-wheel boundary in
   [ADR 0003](decisions/0003-smartpaper-ng-integration.md), the host replaces its vendored wheel
   (under `backend/vendor/` in Iceshelf), re-locks for `iceshelf-capture` only so its
   lockfile pins the new wheel SHA-256, records commit, version, and digest in its adapter ADR /
   release manifest, retains Capture's `LICENSE` and `NOTICE`, the installed wheels' `.dist-info` notices, and OS
   copyright files ([license inventory](native-licenses.md)),
   and builds its scan-worker image with `bubblewrap`, `libseccomp2`, and any required Tesseract
   language packages ([deployment isolation](deployment-isolation.md#required-settings)).
   - Remember that Capture's `Requires-Dist` bounds (`pikepdf`, `pillow`, `pydantic`, `pypdfium2`,
     `typer`, `zxing-cpp`) constrain the host's lockfile across all services sharing that lock
     (ADR 0003).
   - After any in-place package upgrade, **restart every calling process**: strict workers compare
     module locations between caller and child interpreter and stop with `ISOLATION_UNAVAILABLE`
     (`{"worker": "unsupported_installation"}`) if they diverge
     ([runtime compatibility](compatibility.md#python-installation-for-strict-workers)).
   - Host-specific adapter migrations recorded in earlier decisions remain host prerequisites when
     crossing those versions: `plan/5`/`manifest/5` support (`0.1.0a7`), `DeskewRejectedError`
     reason `annotations` fallback (#159), `inspect_features` and `feature-report/5` (`0.1.0a22`),
     `OUTPUT_INVALID` `check` context (`0.1.0a23`), and `plan/6`/`manifest/6` (`0.2.0a3`).
4. **Host suite, PR to host `main`, and separate acceptance (host-owned).** Run the host's own
   backend suite, verify the deployed scan-worker container runs with the required seccomp profile,
   `systempaths=unconfined`, and on AppArmor hosts `apparmor=iceshelf-capture-worker`
   (`docker inspect --format '{{.AppArmorProfile}}' CONTAINER`,
   [deployment isolation](deployment-isolation.md#required-settings)), and open the host vendoring
   PR against the host's `main` branch with the Capture commit, package version, and wheel SHA-256.
   Acceptance is separate on each side; keep the scan lane disabled until the owner authorizes
   activation.

### Capture-owned post-installation gate: `iceshelf-capture readiness --json`

After installing the wheel into the target environment or scan-worker container, run Capture's
own readiness gate ([consumer contract](consumer-contract.md#readiness),
[CLI guide](cli.md#readiness)) with every writable Capture directory the host uses, the host's
chosen free-space threshold, and every OCR language the installation enables (including `osd` when
a recognition profile detects orientation):

```bash
iceshelf-capture readiness --json \
  --directory /srv/spool --directory /srv/jobs \
  --min-free-bytes <HOST_THRESHOLD_BYTES> \
  --ocr-language deu --ocr-language eng --ocr-language osd
```

- **Exit codes:** `0` (`status: "ready"`, no check failed), `3` (`status: "not_ready"`, at least
  one check failed; also under `--error-format json`), `2` (usage or malformed-argument error
  before any check runs), `1` (unexpected failure).
- **No `--isolation` override:** `iceshelf-capture readiness` always runs its synthetic job through the normal
  worker launcher in `strict` mode.
- **No default free-space threshold:** passing `--directory` requires `--min-free-bytes`; Capture
  sets no default threshold.
- **What `iceshelf-capture readiness --json` proves:**
  - `isolation`: one fixed synthetic 72 × 72 pt PDF ran through the strict worker launcher, passed
    the caller/worker Python installation check, and the worker observed all five confinement facts
    (`seccomp_filter`, `no_new_privileges`, `capabilities_dropped`, `user_namespace`, loopback-only
    network).
  - `pdfium`, `qpdf`, `zxing`: `pypdfium2`, `pikepdf`, and `zxing-cpp` satisfy Capture's declared
    `Requires-Dist` bounds, PDFium is a measured build origin (`pdfium-binaries` or
    `sourcebuild-toolchained`) without V8/XFA feature flags and renders the synthetic page, QPDF
    opens the staged input, and zxing-cpp scans a synthetic image.
  - `tesseract` and `tessdata` (when `--ocr-language` is requested): `libtesseract.so.5` loads,
    every requested language's `.traineddata` file exists in the fixed distribution paths, and
    Tesseract 5 initializes with all requested languages. Without `--ocr-language`, `tesseract` is
    `skipped` (`not_requested`) and does not fail readiness.
  - `storage`: each named directory accepts an exclusively created (`O_EXCL | O_NOFOLLOW`),
    4,096-byte synced and removed `.iceshelf-capture-readiness-<random>` file with directory fsync, and has
    unprivileged available space (`f_bavail * f_frsize`) of at least `--min-free-bytes`.
  - `engines`: the report records the exact worker-observed `Engine` identities (`pdfium` with its
    build `origin` when non-default, `pypdfium2`, `pikepdf`, `qpdf`, `zxing-cpp`, and `tesseract`
    with loaded languages and per-language SHA-256 hashes) for the
    [release record](#3-release-record-template-capture-side).
- **What `iceshelf-capture readiness --json` does NOT prove:**
  - **Host-owned health:** queue and lease health, policy availability, publication store/database
    health, authentication/RLS, and HTTP or worker liveness stay with the host (ADR 0003). The
    host combines `readiness/1` with its own checks.
  - **Capacity and load:** the synthetic page is 72 × 72 pt; passing readiness says nothing about
    memory, CPU time, or throughput on real documents or pilot bursts.
  - **Sustained free space:** storage free space is a point-in-time reading, not a reservation or
    admission controller.
  - **Outer container profile and promoter mounts:** check the container's AppArmor profile on the
    host (`docker inspect`) and, where `iceshelf-capture promote` is deployed, run `iceshelf-capture promote --check`
    separately after mount changes ([CLI guide](cli.md#scanner-promoter)).
  - **Optional `mail` extra:** `aiosmtpd` is not checked by `iceshelf-capture readiness`.

## 2. Rollback to the previous wheel

Rolling back means reinstalling a previously pinned Capture wheel, its matching host lockfile /
native dependencies, and a host revision whose imports and schema expectations match that wheel
(restarting all calling processes afterwards).

Capture's current behavior on rollback is strictly fail-closed: **no automatic downgrade or
migration of on-disk artifacts exists**, and every JSON loader uses strict Pydantic models
(`extra="forbid"`, `strict=True`) with closed `schema_version` discriminators.

### Compatibility matrix after reinstalling an older wheel

Every outcome below was verified against the current code (`journal.py`, `resume.py`, `status.py`,
`execution.py`, `batch_execution.py`, `textlayer_execution.py`, `feature_status.py`,
`models_features.py`, `plan_io.py`, `provenance.py`, `textlayer_planning.py`,
`recognition_cache.py`, `artifact_store.py`, `models_promote.py`, `promote_move.py`,
`escl_queue_models.py`, `models_intake.py`).

| State created under the newer wheel | What the older wheel does | Directory mutated? | Required operator action |
| --- | --- | --- | --- |
| **Interrupted run** (no `COMPLETE`), `plan_schema` known to older wheel | `run_status` reports `resumable` (exit 3) because status does not check installed `__version__`. Exception: a text-layer run of `0.2.0a5` whose journal records a published plan with one of the values in the row on completed text-layer runs is `blocked` (`plan_invalid`, exit 4). `apply --resume` rejects with `RESUME_MISMATCH` (`Run.check`: `state.started != self.identity` compares `smartpaper_capture` (the package version), `pikepdf`, `qpdf`, `isolation`, `limits`, `plan_schema`, `plan_digest`, `input_sha256`, `artifacts`, plus `glyphless_font_sha256` for textlayer runs). If the older wheel's feature/plan/deskew preflight rejects the inputs first, it fails before `Run.check` with `UNSUPPORTED_FEATURE`, `DESKEW_REJECTED`, `PLAN_STALE`, or `PLAN_INVALID`. | No (all rejections precede `run.cleanup()`) | After stopping and fencing active writers and holding the host job lease, reinstall the retained newer wheel and its `pikepdf`/`qpdf` versions to finish the run to `COMPLETE`, or — after rechecking run and publication state — explicitly abandon the directory and start a fresh run in a new directory under the older wheel. |
| **Interrupted run** (no `COMPLETE`), `plan_schema` unknown to older wheel (e.g. `plan/5` on `<0.1.0a7`, `textlayer-plan/4` on pre-deskew wheels) | `read_journal` fails `ValidationError` on `Started.plan_schema`: `run_status` reports `blocked` (`journal_invalid`, exit 4), and `apply --resume` raises `RUN_BLOCKED` inside `resume_lock`. If `plan.json` was published with an unknown schema, `run_status` reports `blocked` (`plan_invalid`, exit 4). | No | After stopping and fencing active writers and holding the host job lease, reinstall the retained newer wheel to inspect/finish the run, or — after rechecking run and publication state — abandon the directory and plan/apply anew in a new directory under a schema the older wheel accepts. |
| **Reserved run directory without journal** (crash before first journal append) | `run_status` reports `blocked` (`journal_missing`, exit 4); `apply --resume` raises `RUN_BLOCKED`; fresh Apply raises `OUTPUT_EXISTS` (`FileExistsError`). Same on both versions. | No | Follow [a run directory without a journal](recovery.md#a-run-directory-without-a-journal) under the host lease; no automatic recovery exists. |
| **Completed run** (`COMPLETE` present), all artifact schemas known to older wheel (e.g. rolling back within `0.1.0a22`–`0.1.0a26`) | `run_status` reports `complete` (exit 0): `_verify_complete` checks `COMPLETE`, `plan.json`, `manifest.json`, `features.json`, output hashes, provenance, and journal evidence without comparing `engine_versions["smartpaper_capture"]` to installed `__version__`. `apply --resume` raises `RUN_COMPLETE`; fresh Apply raises `OUTPUT_EXISTS`. Host publication from the receipt stays valid. | No | None for the run itself; host continues from the verified receipt. |
| **Completed run** (`COMPLETE` present), any artifact uses a newer `schema_version` unknown to older wheel (for example `feature-report/5` from `0.1.0a22+` read by `<=0.1.0a21`, or `plan/5`/`manifest/5` read by `<0.1.0a7`) | `_verify_complete` fails `ValidationError` on `_plans`, `_manifests`, `_receipts`, or `feature_status.report_adapter`: `run_status` reports **`blocked` (`complete_invalid`, exit 4)** even though the run on disk is intact. `apply --resume` calls `completed_error`, which sees `run_status != "complete"` and raises **`RUN_BLOCKED`** instead of `RUN_COMPLETE`. `textlayer_planning.source_run` also rejects with `RUN_BLOCKED`. | No | Do not assume the run is corrupt and do not publish from a `blocked` status under the older wheel. Verify/publish completed runs from that schema era before rolling back across a schema bump, or restore the retained newer wheel to verify and publish them. |
| **Completed text-layer run** of `0.2.0a5` whose plan or manifest has `ocr_truncated`, the skip reason `unverifiable_text` or `reserved_font_resource`, or a profile with `geometry.ocr_comparison` | The schema versions are known, but the strict models of `0.2.0a4` and older refuse the new fields and values: `run_status` reports **`blocked` (`complete_invalid`, exit 4)** although the run on disk is intact. Text-layer runs without them stay `complete`. | No | As in the row above: verify and publish such runs with `0.2.0a5` before the rollback, or afterwards with the retained newer wheel. |
| **Stored plan not yet applied** | `parse_plan` accepts `plan/1`–`plan/6` only if the older wheel includes that schema version; unknown schemas fail with `PLAN_INVALID`. For `plan/4`–`plan/6` or PDFs affected by later bug fixes (e.g. widened deskew drift check in `0.1.0a23`, inherited page boxes in `0.1.0a24`, single-precision raster sizing in `0.1.0a25`), the older wheel may reject previously accepted inputs with `OUTPUT_INVALID` or `DESKEW_REJECTED` without publishing `COMPLETE`. | No | Re-plan under the older wheel if a newer schema was emitted, or accept that inputs relying on the newer fix cannot run until rolled forward. |
| **Recognition cache** (`iceshelf-capture recognize --store`) | Within `0.1.0a21`–`0.1.0a26`, `artifact-index/1` and `ocr-geometry/4` remain readable; entries produced under a different PDFium/Tesseract build are cache misses and are neither reused nor deleted. `0.2.0a5` writes `ocr-geometry/5` (#74): the first run after the upgrade misses the `/4` entries and recomputes them. The old entries stay, so an older wheel reuses them after a rollback and misses only what `0.2.0a5` added (`recognition_cache.artifact_key`, `ArtifactStore.lookup`). A damaged blob is never overwritten: `0.2.0a5` recognizes its page again instead of failing, but `0.2.0a4` can fail on it. Rolling back **before `0.1.0a21`** is not renderer-bound: give the older installation a **new, empty store path** ([runtime compatibility](compatibility.md#supported-window)). | Existing blobs stay intact | For rollbacks across `0.1.0a21`, configure a fresh empty store path. |
| **Spool intake** (`intake/1`, `intake-record/1`, `intake-ack/1`) | Schemas are unchanged across current releases; `IntakeRecord.smartpaper_capture` is informational metadata, not version-pinned on read. | No | Normal spool recovery applies. |
| **Promoter / eSCL handover** (`promote-receipt/2`, `escl-devices/2`) | An older binary that only knows `promote-receipt/1` cannot parse `promote-receipt/2`: a leftover `.promoting.json` written as `/2` makes `Handover.recover` raise `CaptureError("Invalid promotion receipt.")` and blocks startup until resolved ([CLI guide](cli.md#scanner-promoter)). Similarly, `0.1.0a13` and earlier fail closed on `escl-devices/2` ([architecture](architecture.md#escl-request-queue-59)). | No | Roll back promoter/eSCL only with zero pending `.promoting.json` receipts, and ensure `escl-devices.json` matches the target wheel's supported schema. |
| **Host API / CLI surface** | Rolling back removes symbols and commands introduced in the newer wheel (for example the `readiness` and `models_readiness` modules and the `readiness` command added in `0.1.0a26`, or `inspect_features`/`source_sha256` added in `0.1.0a22`). | — | Roll back the host revision alongside the wheel and verify with `scripts/check_consumer_imports.py`. |
| **Native dependency coupling (`pypdfium2`)** | Wheels `0.1.0a19` and earlier fail ink measurement and text-layer zones with `WORKER_CRASH` on `pypdfium2` 5.15.x (#185, [runtime compatibility](compatibility.md#not-supported)). | — | Roll back `pypdfium2` to `5.14.0` as well if rolling Capture back to `0.1.0a19` or earlier. |

### What Capture does NOT support on rollback

State these limits explicitly during incident response rather than expecting fallback behavior:

- Capture **never** converts a failed `--resume` into a fresh Apply.
- Capture **never** downgrades or rewrites journals, `features.json`, `plan.json`, `manifest.json`,
  `COMPLETE`, or `promote-receipt/2` files.
- Older wheels have **no forward-compatibility** for newer `schema_version` values: they fail
  closed (`complete_invalid`, `journal_invalid`, `plan_invalid`, `PLAN_INVALID`, or `RUN_BLOCKED`).
- Capture provides **no rollback command**; reinstalling the previous wheel, restoring the previous
  lockfile/container image, and rolling back host adapter code are host operations.

### Versions that must be retained

To resume interrupted runs or verify/publish artifacts created under a rolled-back release without
data loss ([recovery](recovery.md#upgrade)), retain the following for every installation that may
still have an unfinished run or unreconciled artifacts:

1. **Exact Capture handover wheel and its SHA-256** (plus source commit and package version).
2. **Exact locked Python and native runtime versions:** specifically `pikepdf` and its bundled
   `qpdf` (pinned in `journal.started.engine_versions`), `pypdfium2` and its PDFium build/origin
   (required for `0.1.0a19` compatibility and recognition cache hits), plus `pillow`, `pydantic`,
   `typer`, and `zxing-cpp`.
3. **Host lockfile and container image / OS package set:** including `bubblewrap`, `libseccomp2`,
   and for OCR/text-layer runs the exact Tesseract package and `tessdata` (`*.traineddata` and
   `pdf.ttf`, whose SHA-256 is pinned in `textlayer` `Started.engine_versions` as
   `glyphless_font_sha256`).
4. **Matching host revision** that vendors that wheel and calls only its supported import surface.

### Rollback procedure

1. **Pause dispatch and reacquisition, and drain or stop and fence every active writer
   (host-owned).** Follow the writer-fencing steps of
   [recovery](recovery.md#a-run-directory-without-a-journal): pause new scan-lane job claims and
   reacquisition, and wait for every running host and Capture writer to exit or stop and fence them
   so no process can still write to a run directory or publish results. Do not decide to abandon a
   run while any writer is still alive: `iceshelf-capture status` is read-only, does not reserve the
   run, and reports `resumable` (not verified when it gives the reason `writer_active`) while an
   active writer is still progressing, or even `blocked` when it cannot see the writer ([CLI
   guide](cli.md#status-and-resume)), so abandoning an active run can let the old writer complete
   and publish while the rollback starts the same job in a fresh directory.
2. **Hold the host's exclusive job lease, recheck state, and decide per run before moving the
   pin:** Under the held job lease, check the stored plan, original, `iceshelf-capture status DIR --json` on
   the **current (newer)** wheel, and the host's stored documents and publication/acknowledgement
   records ([recovery](recovery.md#a-run-directory-without-a-journal),
   [restore rules](recovery.md#restore-from-a-backup)):
   - Never abandon a run that has reached `complete` or already has host publication records
     (stored document or acknowledgement); verify and publish from its receipt instead.
   - For a verified `resumable` run with all writers stopped/fenced and no host publication: either
     finish it to `COMPLETE` under the newer wheel if safe to do so, or explicitly mark it
     abandoned under the held host lease so a fresh run can start in a new directory after rollback.
   - If rolling back across an additive run-artifact schema bump (such as `0.1.0a22+` -> `<=0.1.0a21`
     for `feature-report/5`), verify and publish any already-`complete` runs from the newer wheel
     before reinstalling the older wheel, or plan to verify them with the retained newer wheel.
     The same applies to completed text-layer runs when rolling back from `0.2.0a5`: their schema
     versions are unchanged, but `0.2.0a4` refuses `ocr_truncated`, `unverifiable_text`,
     `reserved_font_resource`, and a profile with `geometry.ocr_comparison`.
   - If rolling back a promoter/eSCL installation across `promote-receipt/2`, stop the
     promoter/eSCL worker and confirm no pending `.promoting.json` receipt remains.
3. **Reinstall the retained previous wheel, matching lockfile/image, and matching host revision
   (host-owned).** Verify imports with `scripts/check_consumer_imports.py` and restart all calling
   processes.
4. **Re-run post-installation verification:**
   - If the rolled-back wheel is `0.1.0a26` or later, run its `readiness --json` command (under the
     command name of that wheel, see [crossing the rename](#crossing-the-rename)) with the host's
     directories, free-space threshold, and OCR languages.
   - If the rolled-back wheel predates `0.1.0a26` (no `readiness` command), run
     `scripts/isolation-preflight.sh` and the wheel smoke scripts
     ([checking an installed wheel](consumer-contract.md#checking-an-installed-wheel), noting that
     `examples/neutral_consumer.py` and `examples/error_report_smoke.py` require `0.1.0a20+`).
   - Run the host's own readiness checks (queue, lease, policy, publication) before re-enabling
     job dispatch.

## 3. Release record template (Capture side)

This template is the Capture-owned part of the #25 release manifest. It is a documented record
filled in per release candidate/handover — not a new CLI command or runtime schema. Host-owned
fields are explicitly marked for the consuming host to complete when vendoring the wheel.

```yaml
release_record:
  date_utc: "<YYYY-MM-DD>"
  owner_authorization: "<issue/PR or decision reference>"

  capture:
    repository: "blackpenguin-labs/iceshelf-capture"
    source_commit: "<40-char merged main SHA>"
    package_version: "<pyproject.toml / iceshelf_capture.__version__, e.g. 0.2.0a5>"
    handover_wheel:
      file_name: "iceshelf_capture-<version>-py3-none-any.whl"
      sha256: "<sha256 from scripts/build-handoff-wheel.sh>"
      ci_sha256: "<same sha256 from the summary of the CI job handoff-wheel, with its job ID>"
      build_tool: "scripts/build-handoff-wheel.sh (scripts/build-backend.txt, uv 0.12.23, Python 3.12.13, SOURCE_DATE_EPOCH=commit time)"
    github_release: "<URL of the release v<version>, or NOT_PUBLISHED with the reason>"
    optional_extras_included: [] # e.g. [] for pilot; ["mail"] only if explicitly enabled
    ci_evidence:
      core_run_and_job_id: "<GitHub Actions run/job ID on source_commit>"
      docs_run_and_job_id: "<GitHub Actions run/job ID on source_commit>"
      isolation_preflight_job_id: "<GitHub Actions job ID on source_commit>"
      license_inventory_guard: "tests/test_license_inventory.py PASS on source_commit"

  contracts_and_references:
    consumer_contract: "docs/consumer-contract.md @ <short-sha>"
    pdf_support_matrix: "docs/pdf-support.md @ <short-sha>"
    runtime_compatibility: "docs/compatibility.md @ <short-sha>"
    dependency_and_license_inventory: "docs/native-licenses.md @ <short-sha>"
    recovery_runbook: "docs/recovery.md @ <short-sha>"
    rollout_runbook: "docs/rollout.md @ <short-sha>"
    deployment_isolation: "docs/deployment-isolation.md @ <short-sha>"

  runtime_environment:
    python_version: "<e.g. 3.14.x or 3.12.x>"
    platform: "linux-x86_64"
    isolation_mode: "strict"
    container_security:
      seccomp_profile: "deploy/container/seccomp-bwrap.json (generated via make_seccomp_profile.py)"
      apparmor_profile: "iceshelf-capture-worker (verified via docker inspect)"
      systempaths: "unconfined"
    readiness_gate:
      command: "iceshelf-capture readiness --json --directory ... --min-free-bytes <N> [--ocr-language ...]"
      schema_version: "readiness/1"
      status: "<ready | not_ready>"
      # Copy the exact engines array from iceshelf-capture readiness --json:
      engines:
        - name: "pdfium"
          version: "<e.g. 159.0.8149.0 or 156.0.8076.0>"
          parameters: {} # e.g. {"origin": "sourcebuild-toolchained"} when non-default
        - name: "pypdfium2"
          version: "<e.g. 5.15.2 or 5.14.0>"
        - name: "pikepdf"
          version: "<e.g. 10.18.2>"
        - name: "qpdf"
          version: "<e.g. 12.4.2>"
        - name: "zxing-cpp"
          version: "<e.g. 3.1.1>"
        - name: "tesseract" # omit when OCR is not requested
          version: "<e.g. 5.x>"
          parameters: {} # loaded languages and per-language SHA-256 hashes from readiness/1

  profiles_and_policies:
    operating_profile_adr: "docs/decisions/0004-pilot-operating-profile.md"
    data_policy_mode: "local_only (no external providers)"
    recognition_profile_digest: "<sha256 of recognition-profile/1, or none>"
    blank_policy_digest: "<sha256 of blank-policy/1, or none>"
    boundary_policy_digest: "<none — no AI boundary producer approved>"

  advertised_capability_scope:
    included:
      - "Isolated inspect and feature observation (inventory/1, features/4)"
      - "Single-input rotate/reorder/exclude (plan/1-2, manifest/1-2, completion/1)"
      - "Multi-input split/merge/copy and lossless deskew with fit (layout/1-2, plan/3-6, manifest/3-6, completion/2, feature-report/5)"
      - "Journaled resume and read-only status (journal/1, status/1)"
      - "Codes, zones, Tesseract OCR, orientation/skew observations, separator-based proposals, opt-in blank-page exclusion, searchable text layer"
      - "Spool intake (ingest/watch), scanner promoter, eSCL pull/queue (where enabled by host)"
      - "Read-only storage inventory (storage-inventory/1) and Capture readiness gate (readiness/1)"
    excluded:
      - "PDF/A generation or validation (not planned, ADR 0004)"
      - "Automatic release of AI boundary splits (no producer approved, ADR 0004)"
      - "External/cloud OCR, vision, or decision providers (local_only, ADR 0004)"
      - "Scan-to-email receiver (iceshelf-capture mail-receive not deployed for Iceshelf, #67)"
      - "Automatic production deployment or package index publication (ADR 0006)"
      - "Crop, perspective correction, dewarp, MCP server"

  host_integration: # Filled in by the consuming host (e.g. Iceshelf)
    host_repository: "<owner/repository of the host>"
    host_revision: "<40-char commit SHA vendoring this wheel>"
    host_pr: "<PR URL>"
    import_check_result: "<PASS/FAIL of scripts/check_consumer_imports.py on host_revision>"
    host_lock_and_image_ref: "<host uv.lock commit / scan-worker image digest>"
    host_policies_ref: "<host-owned policy / tenant config references>"
    host_readiness_aggregation: "<PASS/NOT_RUN — queue, lease, policy, publication + readiness/1>"
    previous_retained_wheel:
      package_version: "<previous version>"
      sha256: "<previous wheel sha256>"
      host_revision: "<previous host commit SHA>"
```

## 4. Known limits and human review path

Capture does not duplicate authoritative contract limits here; use the linked references directly:

- **Input, batch, and worker bounds; deterministic baseline:**
  [CLI guide: limits and scope](cli.md#limits-and-scope),
  [architecture: native process boundary](architecture.md#native-process-boundary-s2a--adr-0002),
  and [consumer contract: what a consumer can and cannot rely on](consumer-contract.md#what-a-consumer-can-and-cannot-rely-on).
- **PDF features, recorded removals, catalog losses, rejections, unverified features, and no PDF/A:**
  [PDF support matrix](pdf-support.md) and
  [ADR 0004: no PDF/A output](decisions/0004-pilot-operating-profile.md#no-pdfa-output-19c-2026-12-02).
  Outputs are normal PDF only and are never claimed to be sanitized or archival PDF/A.
- **Runtime and container isolation limits:**
  [runtime compatibility: not supported](compatibility.md#not-supported) (Linux x86-64 only for
  strict isolation; Python > 3.14 and aarch64 unverified) and
  [deployment isolation: trade-off and residual risk](deployment-isolation.md#trade-off-and-residual-risk)
  (AppArmor `iceshelf-capture-worker` required for production on AppArmor hosts; hosts without an equivalent
  LSM stay development/pilot hosts).
- **Recovery and storage limits:**
  [recovery: not exercised](recovery.md#not-exercised) (power loss outside guarantee; same-UID
  hostile races out of scope; reserved directory without a journal requires operator action) and
  [storage lifecycle](storage-lifecycle.md) (`iceshelf-capture storage-inventory` is read-only and keeps
  reporting zero eligible files until numeric retention durations are selected in #20 and a
  target restore drill passes under #188).
- **Accepted scanner residual risks and blank-page calibration limits:**
  [ADR 0004](decisions/0004-pilot-operating-profile.md) (Epson ES-C380W T5 double feed and T8
  Wi-Fi drop during upload skipped by owner decision on 2026-10-26 and kept visible as residual
  risks; eSCL has no authentication and relies on the scanner's IP filter),
  [architecture: scanner promoter](architecture.md#scanner-promoter-s5b-23),
  [architecture: eSCL pull adapter](architecture.md#escl-pull-adapter-s5b-58), and
  [architecture: blank pages](architecture.md#blank-pages-in-proposals-145).

### Human review path

Capture produces observations, proposals, structured rejections, and feature reports; **application
code and human operators own every acceptance and operational recovery decision**
([consumer contract](consumer-contract.md#responsibilities)):

1. **Proposals (`proposal/1`–`proposal/3`).** `iceshelf-capture propose` / `proposals.propose` emits
   `status: "ready"` with a `layout` only when `review` is empty; any blocking review item sets
   `status: "review_required"` and `layout: null` (`models_proposal.py`). Blocking reasons cover
   separator ambiguity (`unreadable_separator_candidate`, `conflicting_separators`,
   `consecutive_separators`, `no_document_pages`, `missing_observations`), geometry uncertainty
   (`uncertain_orientation`, `uncertain_skew`), and AI boundary rules (`uncertain_boundary`,
   `missing_boundary_observations`, `boundary_conflicts_with_separator`,
   `ai_split_requires_review`). Under [ADR 0004](decisions/0004-pilot-operating-profile.md), a
   ready separator-sheet proposal may be applied by the host, any proposal with review items waits
   for an operator, no AI boundary producer is approved yet, and `release = review` keeps AI splits
   in operator review ([architecture: AI document boundaries](architecture.md#ai-document-boundaries-68)).
2. **Feature removals, catalog losses, and structured rejections.** Every `plan/1`–`plan/6` run
   publishes `features.json` (`feature-report/5`) listing recorded removals and catalog losses per
   contributing input and output ([PDF support matrix](pdf-support.md#what-a-consumer-receives)).
   Rejected inputs (`INPUT_REJECTED`, `UNSUPPORTED_FEATURE`) and rejected deskew pages
   (`DESKEW_REJECTED` with structured `RejectedDeskew` reasons `page_class`, `unbalanced`,
   `uncertain_paper`, `truncation`, `annotations`) stop before a run directory is created so the
   host can present them to an operator or retry without deskew on the listed pages
   ([ADR 0003](decisions/0003-smartpaper-ng-integration.md),
   [PDF support matrix: deskew](pdf-support.md#deskew)).
3. **Operational stops requiring an operator.** Capture never silently repairs or overwrites a
   blocked run or an ambiguous handover:
   - `RUN_BLOCKED` / `status: blocked` (including `journal_missing`, `journal_invalid`,
     `hash_mismatch`, `unexpected_file`, `complete_invalid`, `plan_invalid`,
     `artifact_index_invalid`) stops publication until an operator inspects and resolves it
     ([recovery](recovery.md#after-a-crash-a-kill-or-a-lost-worker),
     [reserved directory](recovery.md#a-run-directory-without-a-journal)).
   - Quarantined scanner files (`STATE/quarantine/` with `promote-receipt/2`) stay on disk until
     an operator inspects them; moving a file back into staging is the retry path
     ([CLI guide](cli.md#scanner-promoter)).
   - An unresolved `promoting` receipt halts `iceshelf-capture promote` and `iceshelf-capture escl-pull` fail-closed until
     the operator locates the file and resolves the receipt
     ([architecture](architecture.md#scanner-promoter-s5b-23), owner decision 2026-11-01 in ADR
     0004).
4. **Host-owned review workflows.** User-facing review UIs, joining multi-load ADF batches
   (ADR 0004), and presenting `features.json` warnings belong to the host
   ([PDF support matrix](pdf-support.md#what-a-consumer-receives)).

## 5. Remaining `NOT_RUN` items for issue #25

This runbook covers the Capture-side rollout/rollback instructions, release record template,
linked known limits and human review path, and no-auto-deployment boundary. The pilot
acceptance remains open because the following items are still `NOT_RUN`:

| Item | State | Reason / dependency |
| --- | --- | --- |
| Pilot volumes and capacity evidence (queue wait, processing and publication median/p95 latency, peak memory, disk growth, throughput, review/rejection rate, recovery under load with pre-selected thresholds) | `NOT_RUN` | Depends on the operator's load envelope / threshold selection and a capacity run on a disposable target-equivalent setup. |
| Target-host restore, fault, and upgrade drills (target volumes, container limits, coordinated PostgreSQL + file backup/restore, and wheel upgrade/rollback drill on the target host) | `NOT_RUN` | Owner-only target-host drill ([recovery](recovery.md#not-exercised)); local workstation drills and unit/matrix tests do not substitute for target-host evidence. |
| Recovery time and recovery point objectives (RTO / RPO) | `NOT_RUN` | Not yet selected by the owner ([recovery](recovery.md#not-exercised), [storage lifecycle](storage-lifecycle.md#open-operating-choices)). |
| Host readiness aggregation and fault-injected readiness checks (combining Capture's `readiness/1` with Iceshelf's queue/lease, policy, and publication health) | `NOT_RUN` | Owned by Iceshelf (ADR 0003); Capture's `readiness/1` shipped in `0.1.0a26` (PR #222), and host aggregation awaits wheel handover and Iceshelf implementation. |
| Storage lifecycle numeric choices and admission-stop drill (numeric retention/recovery windows, backup cadence/retention, intake-buffer release timing, post-disposition receipt audit window, optional cache cap, numeric disk warning/stop/resume thresholds, target restore drill, and admission-stop drill) | `NOT_RUN` | Ownership, transfer proof, backup scope, event-driven eligibility rules, quarantine disposition, cache classification, mail/legacy scope, the three-tier disk-pressure model, and the restore-drill gate were decided on 2026-12-03 ([ADR 0004](decisions/0004-pilot-operating-profile.md#storage-ownership-acknowledgement-backup-scope-and-retention-eligibility-189-2026-12-03)); numeric choices and target-host drills remain open ([storage lifecycle](storage-lifecycle.md#open-operating-choices)). |
| Representative local pilot document set and real pilot form sample | `NOT_RUN` | Awaits owner-approved local representative pilot set and real form sample ([PDF support matrix](pdf-support.md#not-verified)). |
| Neutral consumer vs Iceshelf side-by-side comparison on identical accepted plans | `NOT_RUN` | Part of end-to-end #25 acceptance once the host pins the candidate wheel and aggregates readiness. |

Accepted residual risks kept visible without reinstating them as go-live gates: Epson ES-C380W
T5 (double feed) and T8 (Wi-Fi loss during upload), skipped by owner decision on 2026-10-26
([ADR 0004](decisions/0004-pilot-operating-profile.md)).
