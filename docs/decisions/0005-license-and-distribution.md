# ADR 0005: Proprietary license and internal distribution only

Status: superseded on 2026-12-06 by
[ADR 0006](0006-public-release-as-iceshelf-capture.md); accepted 2026-10-25 (owner decision in the
session). Issue: #24.

The repository is private and had no license file, so no license was granted, but none was
stated either. SmartPaper NG, also private, consumes the package as a vendored wheel
(ADR 0003). Issue #24 forbids presenting an arbitrary open-source license as approved.

Decisions:

1. **License.** smartpaper-capture is proprietary; all rights reserved. `LICENSE` states this,
   and the package metadata declares `LicenseRef-Proprietary`.
2. **Distribution.** Internal use only. The repository stays private, and the wheel goes only
   to SmartPaper NG through the pinned handoff of ADR 0003. No public repository, no package
   index upload, and no container image for third parties. The classifier
   `Private :: Do Not Upload` makes package indexes reject an accidental upload.
3. **Third-party notices.** Internal deployment images keep the notices of the bundled native
   libraries and data, as recorded in the [native license inventory](../native-licenses.md).
   That inventory is enough for internal use. The complete wheel and container dependency
   review that #24 lists (pikepdf/qpdf, Pillow and codecs, bundled PDFium third-party code,
   distribution copyright files) is required only before any external distribution.
4. **Data.** Private scans, secrets, and run artifacts stay out of Git even though the
   repository is private (unchanged project rule).

Consequences:

- Publishing later, or giving the package or an image to anyone outside internal use, needs a
  new owner decision and a new ADR: the license choice, the complete dependency review, notice
  files, and a release path.
- The license metadata changes the wheel's metadata but not its behaviour or contracts. The
  next wheel handoff to SmartPaper NG carries it without a separate version bump.
