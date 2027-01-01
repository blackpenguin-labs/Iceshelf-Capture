# License and dependency inventory

Status: current for the locked runtime set in `uv.lock`; re-checked on 2026-12-06 for the
public distribution of the wheel ([ADR 0006](decisions/0006-public-release-as-iceshelf-capture.md));
the `packaging` 26.4, `pikepdf` 10.19.0 (QPDF 12.4.4), `typer` 0.29.5, and `zxing-cpp` 3.2.2 rows
re-checked on 2027-01-01 against the installed `.dist-info` metadata and bundled notices on Linux
x86-64 (Python 3.12.16; same license expressions and license file layouts as the versions they
replace). `pypdfium2` remains at the locked 5.15.2.

This document is an engineering inventory, not legal advice, and upstream license identifiers do
not replace the license and notice files shipped inside each wheel or operating-system package.
The project itself is licensed under Apache-2.0 ([LICENSE](../LICENSE), [NOTICE](../NOTICE)).
This inventory records the third-party components of the locked runtime set and the native
prerequisites. It authorizes neither a release nor a deployment.

## Handover wheel and dependency delivery

The reproducible handover wheel built by
[scripts/build-handoff-wheel.sh](../scripts/build-handoff-wheel.sh) (ADR 0003) is a pure-Python
wheel (`iceshelf_capture-<version>-py3-none-any.whl`) built twice with pinned Hatchling
`1.33.0` and `SOURCE_DATE_EPOCH` set to the commit timestamp, then byte-compared before
publishing.

Verified against the built wheel (`iceshelf_capture-0.2.0a5-py3-none-any.whl`):

- **Included in the handover wheel:** only `iceshelf_capture/*.py` and
  `iceshelf_capture-<version>.dist-info/` (`METADATA`, `WHEEL`, `entry_points.txt`,
  `licenses/LICENSE`, `licenses/NOTICE`, `RECORD`).
- **Not included in the handover wheel:** no third-party Python packages, no compiled native
  libraries, no Rust binaries, no fonts, and no OCR language models.
- **How dependencies arrive:** the wheel's `METADATA` declares `Requires-Dist` version bounds
  for the six direct runtime dependencies (`pikepdf`, `pillow`, `pydantic`, `pypdfium2`,
  `typer`, `zxing-cpp`) plus the optional extra `mail` (`aiosmtpd`). Each consumer (Iceshelf
  or another host) installs those third-party distributions from its own lock and deployment
  image; this repository's `uv.lock` pins the exact versions exercised by its own suite.

Because third-party wheels and OS packages are installed by the consumer rather than bundled
into the Capture wheel, every deployment image keeps Capture's `LICENSE` and `NOTICE`, the
installed wheels' `.dist-info` license/notice/SBOM files, and the distribution copyright files of
the host native packages.

## Locked runtime Python dependencies

Scope: the runtime dependency closure of `iceshelf-capture` in `uv.lock`, matching
`uv export --locked --no-dev --no-emit-project` (19 packages: 7 direct, 12 transitive).
The development group (`dev`) and optional extras
(`mail`) are excluded from this table and documented below. Environment-marker dependencies
(such as `colorama` for `sys_platform == 'win32'`) are included conservatively so the lock
closure stays complete across platforms.

License declarations and bundled-notice paths below were read offline from the installed
`.dist-info` directories created by `uv sync --locked` on Linux x86-64 (Python 3.12.13), except
`colorama`, which is marker-excluded on Linux. Where a platform wheel bundles compiled native
libraries or Rust crates, the table names where the wheel carries their notices or SBOMs and
does not claim an independent line-by-line audit of every bundled upstream component.

| Package | Locked version | Role | Declared license | Evidence and bundled notices |
| --- | --- | --- | --- | --- |
| `annotated-doc` | `0.0.5` | Transitive (via `typer`) | `MIT` (`License-Expression`) | `annotated_doc-0.0.5.dist-info/METADATA`, `licenses/LICENSE`. Pure Python. |
| `annotated-types` | `0.8.0` | Transitive (via `pydantic`; also via `typer` -> `pydantic`) | `MIT` (`License-Expression`; classifier `MIT License`) | `annotated_types-0.8.0.dist-info/METADATA`, `licenses/LICENSE`. Pure Python. |
| `colorama` | `0.4.6` | Transitive (via `typer`, marker `sys_platform == 'win32'`) | BSD (classifier `License :: OSI Approved :: BSD License`, read from PyPI's metadata for 0.4.6) | Not installed by `uv sync --locked` on Linux x86-64; Windows is unsupported ([runtime compatibility](compatibility.md)). Pinned in `uv.lock` (`colorama-0.4.6-py2.py3-none-any.whl`, SHA-256 equal to PyPI's on 2026-12-06). Pure Python. |
| `lxml` | `6.1.3` | Transitive (via `pikepdf`) | `BSD-3-Clause` (`License`) | `lxml-6.1.3.dist-info/METADATA`, `licenses/LICENSE.txt`, `licenses/LICENSES.txt`. Platform wheel compiles C extensions (`lxml/*.so`) bundling static native libraries (libxml2 2.14.6, libxslt 1.1.43, libexslt, zlib, iconv) and mixed-license components; wheel notices live in `lxml-6.1.3.dist-info/licenses/LICENSES.txt` (not independently audited component by component). |
| `markdown-it-py` | `4.2.0` | Transitive (via `typer` -> `rich`) | `MIT` (classifier `License :: OSI Approved :: MIT License`) | `markdown_it_py-4.2.0.dist-info/METADATA` (no `License-Expression` or `License` header), `licenses/LICENSE`, `licenses/LICENSE.markdown-it`. Pure Python. |
| `mdurl` | `0.1.2` | Transitive (via `typer` -> `rich` -> `markdown-it-py`) | `MIT` (classifier `License :: OSI Approved :: MIT License`) | `mdurl-0.1.2.dist-info/METADATA` (no `License-Expression` or `License` header), `mdurl-0.1.2.dist-info/LICENSE`. Pure Python. |
| `packaging` | `26.4` | Direct (also via `pikepdf`) | `Apache-2.0 OR BSD-2-Clause` (`License-Expression`) | `packaging-26.4.dist-info/METADATA`, `licenses/LICENSE`, `licenses/LICENSE.APACHE`, `licenses/LICENSE.BSD`. Pure Python. |
| `pikepdf` | `10.19.0` | Direct | `MPL-2.0` (`License-Expression`) | `pikepdf-10.19.0.dist-info/METADATA`, `licenses/LICENSE.txt`. Platform wheel bundles native libraries in `pikepdf.libs/` (QPDF 12.4.4 `libqpdf`, `libjpeg`) and data files under `pikepdf/pdfa/`; third-party notices are in `pikepdf-10.19.0.dist-info/licenses/third-party-licenses/` (indexed by `README.md`) and `sboms/auditwheel.cdx.json` (not independently audited component by component). |
| `pillow` | `13.0.0` | Direct (also via `pikepdf`) | `MIT-CMU` (`License-Expression`) | `pillow-13.0.0.dist-info/METADATA`, `licenses/LICENSE`. Platform wheel bundles compiled native image, font, and codec shared libraries in `pillow.libs/` (18 shared objects on Linux x86-64); bundled library notices are appended in `pillow-13.0.0.dist-info/licenses/LICENSE` and listed in `sboms/pillow-13.0.0.cdx.json` and `sboms/auditwheel.cdx.json` (not independently audited component by component). |
| `pydantic` | `2.14.4` | Direct (also via `typer`) | `MIT` (`License-Expression`) | `pydantic-2.14.4.dist-info/METADATA`, `licenses/LICENSE`. Pure Python. |
| `pydantic-core` | `2.50.5` | Transitive (via `pydantic`; also via `typer` -> `pydantic`) | `MIT` (`License-Expression`) | `pydantic_core-2.50.5.dist-info/METADATA`, `licenses/LICENSE`. Platform wheel compiles a Rust extension (`pydantic_core/_pydantic_core.*.so`) bundling Rust crates; the wheel's crate CycloneDX SBOM is at `pydantic_core-2.50.5.dist-info/sboms/pydantic-core.cyclonedx.json` (101 components; not independently audited crate by crate). |
| `pygments` | `2.21.0` | Transitive (via `typer` -> `rich`) | `BSD-2-Clause` (`License-Expression`) | `pygments-2.21.0.dist-info/METADATA`, `licenses/LICENSE`, `licenses/AUTHORS`. Pure Python. |
| `pypdfium2` | `5.15.2` | Direct | `BSD-3-Clause, Apache-2.0, dependency licenses` (`License`) | `pypdfium2-5.15.2.dist-info/METADATA`, `licenses/LICENSES/` (`Apache-2.0.txt`, `BSD-3-Clause.txt`, `CC-BY-4.0.txt`). The locked Linux wheel bundles `pypdfium2_raw/libpdfium.so` (PDFium `159.0.8149.0`, origin `sourcebuild-toolchained`, from `pypdfium2_raw/version.json`; see [runtime compatibility](compatibility.md)). Bundled PDFium and third-party native notices are under `pypdfium2-5.15.2.dist-info/licenses/BUILD_LICENSES/` (not independently audited file by file). |
| `rich` | `15.0.0` | Transitive (via `typer`) | `MIT` (`License`; classifier `MIT License`) | `rich-15.0.0.dist-info/METADATA`, `licenses/LICENSE`. Pure Python. |
| `shellingham` | `1.5.4` | Transitive (via `typer`) | `ISC License` (`License`; classifier `ISC License (ISCL)`) | `shellingham-1.5.4.dist-info/METADATA`, `shellingham-1.5.4.dist-info/LICENSE`. Pure Python. |
| `typer` | `0.29.5` | Direct | `MIT` (`License-Expression`) | `typer-0.29.5.dist-info/METADATA`, `licenses/LICENSE`. Pure Python; vendors Click code under `typer/_click/` with its BSD-3-Clause notice at `typer/_click/LICENSE.txt`. |
| `typing-extensions` | `4.16.0` | Transitive (via `pydantic`, `pydantic` -> `pydantic-core`, `pydantic` -> `typing-inspection`; also via `typer` -> `pydantic`) | `PSF-2.0` (`License-Expression`) | `typing_extensions-4.16.0.dist-info/METADATA`, `licenses/LICENSE`. Pure Python. |
| `typing-inspection` | `0.4.4` | Transitive (via `pydantic`; also via `typer` -> `pydantic`) | `MIT` (`License-Expression`) | `typing_inspection-0.4.4.dist-info/METADATA`, `licenses/LICENSE`. Pure Python. |
| `zxing-cpp` | `3.2.2` | Direct | `Apache-2.0` (`License-Expression`) | `zxing_cpp-3.2.2.dist-info/METADATA`, `licenses/LICENSE`. Platform wheel compiles C++ extension `zxingcpp/zxingcpp.abi3.so` dynamically linked against host C/C++ runtime libraries (`libstdc++`, `libgcc_s`, `libc`, `libm`, `ld-linux-x86-64`). |

[tests/test_license_inventory.py](../tests/test_license_inventory.py) guards this table and the
`mail`-extra table below offline against `uv.lock`: it computes the closure of
`iceshelf-capture` (no dev groups, conservative over environment markers, optional extras
checked separately), compares both package membership and every package's `Locked version`
against all matching `[[package]]` entries in `uv.lock`, and fails on missing packages,
non-runtime rows, or version drift.

### PDFium 161 qualification pending

The Linux x86-64 wheels for `pypdfium2` 5.16.0 and 5.16.1 both bundle PDFium `161.0.8216.0`
from `sourcebuild-toolchained` with no feature flags. The `License` field and the three files in
`licenses/LICENSES/` match 5.15.2. All 37 `License-File` entries in each candidate's `.dist-info/METADATA`
are present under its `licenses/` directory. Compared with 5.15.2, both wheels move the libyuv
notice from `BUILD_LICENSES/pbin_and_sbuild/libyuv.txt` to `BUILD_LICENSES/libyuv.txt`. The notice
contents, including libyuv's, are byte-identical across the three wheels.

[PR #99](https://github.com/blackpenguin-labs/Iceshelf-Capture/pull/99) carries the remaining
5.16.0 lock update from [PR #95](https://github.com/blackpenguin-labs/Iceshelf-Capture/pull/95).
Fresh installations of the candidate wheel on Python 3.12 and 3.14 resolved 5.16.1, which the
existing `core-checks` range assertion rejects. Local strict worker tests for both releases
stopped at `ISOLATION_UNAVAILABLE` because bubblewrap could not create user namespaces. The
local preflight also found that the Tesseract data required by the suite were missing.

To qualify the update, use a disposable Linux checkout as an unprivileged user on a runner that
passes `scripts/isolation-preflight.sh` and has `deu`, `eng`, `osd`, and `pdf.ttf`. Start with
the exact candidate lock using `uv sync --locked` and run
`ICESHELF_CAPTURE_TEST_ISOLATION=strict uv run --no-sync pytest`. To repeat with 5.16.1, sync a
second environment from the same lock, install only `pypdfium2==5.16.1` there with
`uv pip install --no-deps`, and invoke that environment's Python directly for the strict suite.
Run the fresh wheel smokes on Python 3.12 and 3.14 and retain the 5.14.0 floor checks described in
[runtime compatibility](compatibility.md#how-the-evidence-is-produced). Record successful
qualification before updating the supported range and locked inventory on `main`. Discard the
test environments afterward.

## System native tools and OCR data

System packages and language data are distribution prerequisites, never vendored into the
Capture wheel or downloaded by the core. Record the actual distribution package versions and
retain their copyright/notice files when building a deployment image. Strict isolation also
requires the host OS packages `bubblewrap` and `libseccomp`
([ADR 0002](decisions/0002-native-work-isolation.md),
[deployment isolation](deployment-isolation.md)).

| Component | Role | Upstream license / redistribution evidence |
| --- | --- | --- |
| Tesseract 5, `libtesseract.so.5` | Child-only OCR C API | Apache-2.0; [upstream LICENSE](https://github.com/tesseract-ocr/tesseract/blob/main/LICENSE) |
| Tesseract `tessdata/pdf.ttf` | Embedded synthetic glyphless font for invisible searchable text (#11b) | Shipped with Tesseract under Apache-2.0; [upstream font](https://github.com/tesseract-ocr/tesseract/blob/main/tessdata/pdf.ttf) and [LICENSE](https://github.com/tesseract-ocr/tesseract/blob/main/LICENSE). Read from distribution tessdata in the worker, never vendored or replaced with a system font. Retain the distribution's notices when redistributing embedded derivatives. Exact font SHA-256 is bound in each text-layer plan/manifest. |
| Leptonica | Tesseract's image support dependency | BSD-2-Clause; [upstream license](https://github.com/DanBloomberg/leptonica/blob/master/leptonica-license.txt); packaged codec dependencies have their own notices |
| `deu.traineddata`, `eng.traineddata` | Distribution-provided OCR language models | Apache-2.0 in upstream [tessdata](https://github.com/tesseract-ocr/tessdata/blob/main/LICENSE), [tessdata_fast](https://github.com/tesseract-ocr/tessdata_fast/blob/main/LICENSE), and [tessdata_best](https://github.com/tesseract-ocr/tessdata_best/blob/main/LICENSE); verify the chosen distribution's data provenance/copyright files |
| `osd.traineddata` | Opt-in orientation/script detection (#12a) | Apache-2.0 in upstream [tessdata](https://github.com/tesseract-ocr/tessdata/blob/main/LICENSE); use the distribution package's data and retain its notices. No download or vendoring. Exact SHA-256 is recorded as `osd` in orientation provenance and in OCR provenance/cache identity when orientation is enabled. |

The binding is in-house Python/ctypes; no tesserocr, OCRmyPDF, or pytesseract is installed.
Tesseract and model hashes are recorded in OCR provenance. PSM 3/6 alone do not use
`osd.traineddata`; the optional geometry orientation detector loads it through a separate OSD
handle (PSM 0) and records its hash. Its mere installation does not imply use. No private
corpus or data is part of this inventory.

## Optional extras and non-runtime dependency groups

### Optional extra `mail`

Declared under `[project.optional-dependencies].mail` in `pyproject.toml` for `iceshelf-capture mail-receive`
(#67, closed as not planned for Iceshelf; unused unless a consumer explicitly installs
`iceshelf-capture[mail]`). Excluded from the default runtime closure above and checked
separately by [tests/test_license_inventory.py](../tests/test_license_inventory.py). Installed in
the local `uv sync --locked` environment because `aiosmtpd` is also in `[dependency-groups].dev`.

| Package | Locked version | Role | Declared license | Evidence |
| --- | --- | --- | --- | --- |
| `aiosmtpd` | `1.4.6` | Direct (`mail` extra) | `Apache-2.0` (`License`; classifier `Apache Software License`) | `aiosmtpd-1.4.6.dist-info/METADATA`, `LICENSE`, `NOTICE`. Pure Python. |
| `atpublic` | `9.0.0` | Transitive (via `mail` -> `aiosmtpd`) | `Apache-2.0` (`License`; classifier `Apache Software License`) | `atpublic-9.0.0.dist-info/METADATA`, `licenses/LICENSE`. Pure Python. |
| `attrs` | `26.1.0` | Transitive (via `mail` -> `aiosmtpd`) | `MIT` (`License-Expression`) | `attrs-26.1.0.dist-info/METADATA`, `licenses/LICENSE`. Pure Python. |

### Non-runtime dependency group `dev`

`pyproject.toml` defines one non-runtime `[dependency-groups]` entry, `dev`, for tests and
checks. It is never installed with the runtime wheel and is outside the runtime closure.
`numpy` is not locked: it was never a runtime dependency and is not imported under
`src/iceshelf_capture/`.

## Updating the inventory

When [tests/test_license_inventory.py](../tests/test_license_inventory.py) fails after a
`uv.lock` update (for example a Dependabot bump or a new dependency), do not edit only the
`Locked version` column:

1. Run `uv sync --locked` so the local environment matches `uv.lock`.
2. For each added or updated package, inspect the installed distribution's `.dist-info/METADATA`
   (`License-Expression`, `License`, license classifiers), its license/notice files
   (`.dist-info/licenses/`, `LICENSE`, `NOTICE`), and any bundled native libraries, vendored
   code, or SBOMs (`*.libs/`, `sboms/*.cdx.json`, `LICENSES.txt`, `BUILD_LICENSES/`).
3. Update `Locked version`, `Declared license`, and `Evidence and bundled notices` together so
   the evidence column remains truthful to the new wheel (including updated `.dist-info` paths,
   bundled library versions, or SBOM component counts). If a package is marker-excluded on
   Linux (such as `colorama`), record that honestly instead of guessing.
4. If `uv.lock` resolves more than one `[[package]]` version for a single package name across
   environment markers, list every locked version backtick-quoted and comma-separated in the
   `Locked version` cell (for example `` `1.0.0`, `2.0.0` ``).

## Public distribution review

Under [ADR 0006](decisions/0006-public-release-as-iceshelf-capture.md) the wheel may be distributed
publicly under Apache-2.0. The complete dependency review that the superseded ADR 0005 required
before external distribution was done on 2026-12-06 for the pure-Python wheel:

- **Wheel contents.** A `py3-none-any` wheel with only this project's modules and its
  `.dist-info` (`METADATA`, `WHEEL`, `entry_points.txt`, `licenses/LICENSE`,
  `licenses/NOTICE`, `RECORD`). No third-party code, native library, font, or model is
  bundled.
- **Runtime closure.** All 19 packages of the locked runtime closure (6 direct, 13 transitive,
  including the Windows-only `colorama`) and the 3 packages of the optional extra `mail` declare
  a license in their metadata, recorded in the tables above and re-read from the installed
  `.dist-info` with `uv sync --locked` on Linux x86-64 (`colorama` from PyPI's metadata). The
  declared licenses are MIT, MIT-CMU, BSD-2-Clause, BSD-3-Clause, BSD, ISC, PSF-2.0,
  `Apache-2.0 OR BSD-2-Clause`, Apache-2.0, and MPL-2.0 (`pikepdf`); `pypdfium2` adds the
  licenses of the libraries in its bundled PDFium binary (`BUILD_LICENSES/`, not audited file by
  file). All of them allow a separately installed dependency of an Apache-2.0 project. `pikepdf` is used unmodified as a
  separate package, so MPL-2.0's file-level conditions apply to `pikepdf`'s own files only.
- **Bundled native code of dependencies.** `pikepdf`, `pillow`, `pypdfium2`, `lxml`,
  `pydantic-core`, and `zxing-cpp` ship platform wheels with native code and carry their own
  notices and SBOMs, as listed in the evidence column. They are distributed by their own
  projects, not by this one.
- **Material in this repository.** The AppArmor worker profile under `deploy/container/` is
  derived from Moby's `docker-default` template (Apache-2.0); [NOTICE](../NOTICE) records it.
  The seccomp profile builder downloads Moby's default profile at build time; nothing from it is
  committed or packaged.
- **Not reviewed.** Container images are not published, so their operating-system packages,
  Tesseract data, and fonts are outside this review. Publishing an image needs its own review.
