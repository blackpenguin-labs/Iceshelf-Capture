# Runtime compatibility

Status: current, introduced with 0.1.0a20.
This page states which runtime and native dependency combinations a consumer can rely on, and
the evidence behind each. A combination is supported when that evidence exists. A resolver that
accepts a combination is not evidence: `iceshelf-capture inspect` passed on installations whose ink
measurement failed (#185), because an inventory does not rasterize.

## Supported window

| Dimension | Supported | Evidence |
| --- | --- | --- |
| Python | 3.12, 3.13, 3.14 | 3.12 is the floor and runs the full strict suite in CI on every change. 3.14 is what Iceshelf runs (`requires-python >=3.14` there); CI checks a fresh installation on it, and the full strict suite is measured below. 3.13 is measured below only |
| Platform | Linux x86-64 | CI runner (Ubuntu 24.04) and the measured hosts below |
| Isolation | `strict` for production; `limits-only` only for trusted local input | [ADR 0002](decisions/0002-native-work-isolation.md); the whole suite runs through strict workers in CI |
| Strict prerequisites | bubblewrap, unprivileged user namespaces, libseccomp; in containers the options of [deployment isolation](deployment-isolation.md) | `scripts/isolation-preflight.sh` in CI; bubblewrap 0.9.0 (Ubuntu 24.04) and 0.12.0 (Debian 13) on an AppArmor host, 2026-10-31; 0.13.1 on the measured workstation |
| pypdfium2 | `>=5.14,<5.16`: 5.14.0, 5.15.0, 5.15.2 | 5.15.2 is locked and runs the full strict suite in CI. 5.14.0, the lowest admitted release and the one Iceshelf uses, runs in CI in a fresh installation pinned to it on Python 3.14; CI's other fresh installations select the newest admitted release. All three are measured below. 5.15.1 is yanked upstream |
| PDFium binary | `pdfium-binaries` (pypdfium2 5.14.0 wheel), `sourcebuild-toolchained` (5.15 wheels) | In CI the strict suite runs the `sourcebuild-toolchained` build of the locked 5.15.2 (PDFium 159), and the pinned 5.14.0 installation runs the `pdfium-binaries` build (PDFium 156) and fails unless the ink engine records that build. Both are measured below. The binary's origin and feature flags are part of the recorded engine identity ([architecture](architecture.md#blank-pages-in-proposals-145)) |
| pikepdf, pillow, pydantic, typer, zxing-cpp | `pikepdf>=10.10,<11`, `pillow>=13,<14`, `pydantic>=2.12,<3`, `typer>=0.19,<1`, `zxing-cpp>=3.1.1,<4` | `uv.lock` in CI; every floor together, with pypdfium2 5.14.0, in the CI job `core-floors` (full strict suite and the examples against the installed wheel); the newest admitted releases in CI's fresh installations (inspect, ink, page image, OCR, plan, apply, receipt) |
| packaging | `packaging>=24` | Used by the readiness checks to compare versions. `uv.lock` in CI; the floor runs in `core-floors` with the others |
| Tesseract (OCR only) | 5.x with the language data of the profile and `osd` for orientation | The CI runner image's package; 5.5.4 on the measured workstation |
| Extras | `mail` for `iceshelf-capture mail-receive` | Its tests run in the default suite |

Since 0.1.0a21 a recognition store (`iceshelf-capture recognize --store`) is bound to the PDFium build that
produced its entries (#195). Both admitted builds can share one store; a result of one is not
reused under the other, and a store written by 0.1.0a20 or earlier is neither reused nor
deleted. A program before 0.1.0a21 should get a new, empty store path after a rollback.

### Python installation for strict workers

Install the wheel and its dependencies into one virtual environment. An editable checkout with
`uv sync --locked` also works. Before a strict worker receives document data, the caller and
the isolated interpreter compare where Python finds Capture, Pydantic, pikepdf, Pillow, the
PDFium packages, zxing-cpp and their worker bootstrap dependencies. Both must find the same
installed module files and package directories. The check looks up module locations without
importing PDF or imaging code.

An extra site directory added by a `.pth` file, as in a `uv run --with` overlay, can make a
required package invisible to the worker or cause it to select a system copy. In either case
strict processing stops with `ISOLATION_UNAVAILABLE` and context
`{"worker":"unsupported_installation"}`. Install the wheel in a fresh virtual environment and
restart the caller. An operator upgrading packages in place must also restart the calling
process. Successful checks are cached for the module locations the caller sees.

The Python check applies to worker packages. The optional mail receiver, measurement tools,
Tesseract and its language data have their own prerequisites. The shell isolation preflight
can run before Capture is installed and checks the host's isolation facilities.

## Not supported

- Python below 3.12. Python above 3.14 is unverified: `requires-python` has no upper bound,
  because a cap would break the universal lock of a consumer that itself has none. A newer
  Python becomes supported when it is added to the table above with evidence.
- pypdfium2 below 5.14 or from 5.16 on. The package metadata excludes them until a full strict
  suite run is recorded here. The 5.16.0 update proposed in #95 is held back at 5.15.2 until an
  isolated strict-suite run for its PDFium 161 build is recorded; without that measurement the
  combination must not be reported as supported or `ready`.
- 0.1.0a19 and earlier together with the pypdfium2 5.15 wheels: ink measurement and text-layer
  zones fail with `WORKER_CRASH` (#185). Those versions need pypdfium2 5.14.
- A PDFium binary of another origin (system library, own source build) or with the V8/XFA flags.
  Since 0.1.0a20 such a build is reported correctly in the engine parameters, but it has not
  been measured.
- Strict isolation on macOS or Windows; it is not implemented. Containers need the documented
  seccomp and AppArmor settings. The `isolation-container` CI job checks them for the two images
  it builds, not for an image of the host's own.
- The dependency releases that 0.2.0a3 and earlier still admitted (#58). With all of the old
  floors together no PDF could be processed, while `readiness` reported `ready`: pikepdf below
  10.10 crashes on links, outlines, and optional content, and below 10.3 on every PDF; pydantic
  below 2.12 ignores `exclude_if`, so the profile digest differs; typer below 0.18 ends a usage
  error in a traceback with a current click; zxing-cpp 3.1.0 fails
  `test_real_recognition_to_proposal`. A host that keeps an older wheel pins the floors above
  itself.

## How the evidence is produced

1. **CI, every functional change.** The four `core-tests` jobs run the full suite through strict
   workers on Python 3.12 with `uv.lock`, one shard each, and the required check `core` passes
   only when all of them, `core-checks`, and `core-floors` succeeded (#30, #58).
2. **CI, fresh installations.** The job `core-checks` installs the built wheel with normal dependency
   resolution on Python 3.12 and 3.14, outside the source tree, and runs
   [examples/native_smoke.py](../examples/native_smoke.py) (inspect, ink, page image, OCR),
   [examples/neutral_consumer.py](../examples/neutral_consumer.py) (plan, apply, status, receipt,
   publication), and [examples/error_report_smoke.py](../examples/error_report_smoke.py) (the
   `error/1` codes of five failures through the CLI) in strict mode. It fails if the resolved
   pypdfium2 is outside the range above.
   A third installation on Python 3.14 pins pypdfium2 5.14.0. Normal resolution selects the
   newest admitted release, so without the pin the lowest one would run nowhere in CI once the
   lock moved past it (#206). It fails unless exactly 5.14.0 is installed and the ink engine
   records PDFium 156 from `pdfium-binaries`, and runs the same three examples.
   The full suite does not run on 3.14 in CI: it would add another strict suite to every run.
3. **CI, lowest admitted dependencies.** The job `core-floors` installs the built wheel on Python
   3.12 with every direct dependency at the floor that `pyproject.toml` declares
   ([scripts/dependency_floors.py](../scripts/dependency_floors.py)) and fails unless exactly
   these versions are installed. It then runs the three examples, checks that a usage error
   exits with 2, and runs the full strict suite in four shards against the installed wheel. The
   test tools and the transitive dependencies are not at their lowest versions (#58).
4. **Measured combinations.** A full strict suite run in a disposable environment, recorded in
   the table below with its revision. Repeat it for the affected rows when a dependency range,
   the Python window, or the isolation code changes.
5. **Containers.** The `isolation-container` job on every push and pull request, or its steps by
   hand on an AppArmor host, when the image, bubblewrap, or the security profile changes.

Widening a range or the Python window needs a recorded run for the new combination first.
A Dependabot update of `uv.lock` inside the declared ranges is covered by step 1.

## Measured combinations

Full strict suite (`ICESHELF_CAPTURE_TEST_ISOLATION=strict`, four workers) at `0ed5ad3`, 2026-11-10, on a
CachyOS workstation (kernel 7.3, bubblewrap 0.13.1, Tesseract 5.5.4), with pikepdf 10.17.0
(qpdf 12.4.2), pillow 13.0.0, and pydantic 2.14.1 from the `uv.lock` of that revision. This is a
dated record: the lock has moved since (pypdfium2 5.15.2 since #206, 2026-12-01, and pikepdf
10.19.0 since #95), and CI runs the current lock (step 1). The three skips are the two optional
ONNX modules and one inapplicable scale case.

| Python | pypdfium2 | PDFium | Result |
| --- | --- | --- | --- |
| 3.12.13 | 5.15.2 | 159.0.8149.0, sourcebuild-toolchained | PASS: 3736 passed, 3 skipped |
| 3.14.9 | 5.14.0 | 156.0.8076.0, pdfium-binaries | PASS: 3736 passed, 3 skipped |
| 3.12.13 | 5.15.0 | 159.0.8146.0, sourcebuild-toolchained | PASS: 3736 passed, 3 skipped |
| 3.13.13 | 5.14.0 | 156.0.8076.0, pdfium-binaries | PASS: 3736 passed, 3 skipped |
| 3.14.9 | 5.15.2 | 159.0.8149.0, sourcebuild-toolchained | PASS: 3736 passed, 3 skipped |

On that date Python 3.12 with pypdfium2 5.14.0 was the CI combination. Since #206 the strict
suite runs Python 3.12 with the locked 5.15.2, and 5.14.0 runs in the pinned fresh installation
on Python 3.14 (step 2). A fresh installation on 2026-11-10 resolved pikepdf 10.18.0, pydantic
2.14.3, and pypdfium2 5.15.2; the fresh-installation checks passed with them on Python 3.12.13
and 3.14.9. Iceshelf's vendored 0.1.0a17 wheel passed `native_smoke.py` and the reference
consumer as of `6ed79f6` on Python 3.14.9 with pypdfium2 5.14.0; the reference consumer and
`error_report_smoke.py` need 0.1.0a20 since they use the error codes of #187.

All floors together (pikepdf 10.10, pillow 13, pydantic 2.12, pypdfium2 5.14.0, typer 0.19, and
zxing-cpp 3.1.1 on Python 3.12) passed the full strict suite on 2026-12-26 in an Ubuntu 24.04
container (bubblewrap 0.9.0, Tesseract 5.3.4) with 3892 passed and 4 skipped (#58). Since then
the CI job `core-floors` repeats that run on every functional change (step 3).
