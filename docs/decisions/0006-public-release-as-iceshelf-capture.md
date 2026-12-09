# ADR 0006: Public release as iceshelf-capture

Status: accepted, 2026-12-06 (owner order and owner decisions of that day); names amended
2026-12-07 ([amendment](#amendment-2026-12-07-iceshelf-capture)); copyright holder amended
2026-12-09 (owner decision: the GitHub account name `plagor44-ux`). Supersedes
[ADR 0005](0005-license-and-distribution.md).

ADR 0005 kept the package proprietary and internal, and required a new owner decision before
any publication: the license, a complete dependency review, notice files, and a release path.
The owner decided to continue the processing core as a public project, Iceshelf Capture
(`iceshelf-capture`), in the GitHub organization `blackpenguin-labs` of the organization
BlackPenguin. This ADR records that decision.

## Decisions

1. **License.** Apache License 2.0, copyright holder `plagor44-ux`. `LICENSE` holds the canonical
   license text with the holder in the appendix line, `NOTICE` names the product, the holder,
   and the third-party material in the tree. The package metadata declares
   `License-Expression: Apache-2.0` and ships both files; the classifier
   `Private :: Do Not Upload` is removed.
2. **Names.** The rename is mechanical and has no compatibility layer:

   | Old | New |
   | --- | --- |
   | Distribution `smartpaper-capture` | `iceshelf-capture` |
   | Import package `smartpaper_capture` | `iceshelf_capture` |
   | CLI command `spdf` | `iceshelf-capture` (no `spdf` alias) |
   | Environment prefixes `SPCAP_` and `SMARTPAPER_CAPTURE_`, including `SPCAP_TEST_ISOLATION` | `ICESHELF_CAPTURE_`, including `ICESHELF_CAPTURE_TEST_ISOLATION` |
   | Internal names `spcap-*` (AppArmor profiles `spcap-worker` and `spcap-control` with their files, the preflight image, `/opt/spcap`) and the prefixes of temporary files that nothing reads back (`spdf-`, `spdf-batch-`, `spcap-probe-`, `.spcap-promote-check-`, `.spcap-readiness-`) | `iceshelf-capture-*` |
   | Prose "SmartPaper Capture" and the host "SmartPaper NG" | "Iceshelf Capture" and "Iceshelf" |

   The first version under the new name is `0.2.0a1`; the new minor line marks the
   incompatible rename.

   Names that are persisted on disk or inside outputs keep their old literal: existing run
   directories, intake stores, spools, and output PDFs carry them, and this package and the
   Iceshelf adapter read them back:
   the control directory `.spcap/` of a run with its journal, lock, state, and artifact store,
   and the `.spcap/artifacts` store of a recognition store; the spool names `.spcap-moving-<id>`,
   `.spcap-ingest.lock`, and `.spcap-promote-<id>`; the `.spdf-<random>` publication
   temporaries that intake, promotion recovery, mail-store recovery, and the storage inventory
   recognize after a crash; `.spcap-mail-<id>` and `.spcap-mail-private` in the mail staging
   directory; the `smartpaper_capture` version key of the journal's engine metadata, the
   manifest's `engine_versions`, `intake-record/1`, and `escl-result/1`; and the text-layer font
   resources `/SPCAPText`, `/SPCAPGlyphless`, and `/SPCAPUnicode` in output PDFs. None of them
   is derived from the package name; `tests/test_persisted_names.py` pins them. Renaming any of
   them changes a persisted format and needs an owner decision of its own. Two probe files
   that a hard exit can leave behind are renamed with the rest, because nothing reads them back:
   `.spcap-readiness-<random>` and `.spcap-promote-check-<hex>`. Hosts that delete such
   leftovers by name see the old prefix only from earlier wheels
   ([rollout](../rollout.md#crossing-the-rename)).
3. **Distribution.** The source is published as the GitHub repository
   `blackpenguin-labs/iceshelf-capture`, created from one fresh initial commit of the cleaned
   and renamed tree. The previous repository stays private as the archive, with its history,
   issues, and pull requests; none of them move. No package index upload, release, tag, or
   container image is part of this decision. Each of those needs its own owner decision.
4. **CI trust model.** The public repository runs its workflows on GitHub-hosted runners only.
   Self-hosted runners are not used, because a public repository can run code from pull
   requests on them. The organization allows only its own actions, actions created by GitHub,
   and `astral-sh/setup-uv`, each pinned to a full commit SHA; workflows from forks of external
   contributors need approval; `GITHUB_TOKEN` is read-only by default.
5. **Relation to Iceshelf.** Iceshelf (formerly SmartPaper NG) keeps its vendored
   `smartpaper-capture` `0.1.0a26` wheel until it switches to an `iceshelf-capture` release in a
   task of its own. There is no compatibility shim: no `smartpaper_capture` import alias, no
   `spdf` command, and no `SPCAP_` fallback. ADR 0003's boundary (pinned wheel, adapter in the
   host) is unchanged.
6. **Dependency review.** The wheel is pure Python and contains only this project's own code
   (`py3-none-any`). Third-party packages are installed by the consumer from its own lock and
   keep their own licenses and notices. The review of the locked runtime closure (19 packages
   including the Windows-only `colorama`) and of the optional extra `mail` (3 packages) is
   recorded in the [license and dependency inventory](../native-licenses.md#public-distribution-review);
   every package declares a license compatible with distributing this project under
   Apache-2.0 (MIT, MIT-CMU, BSD variants, ISC, PSF-2.0, Apache-2.0,
   `Apache-2.0 OR BSD-2-Clause`, and MPL-2.0 for `pikepdf`, which is used unmodified as a
   separate package). `pypdfium2` declares BSD-3-Clause and Apache-2.0 plus the licenses of the
   native libraries in its PDFium binary; those notices ship in its wheel and were not audited
   file by file. Container images are not published, so their dependency trees are not
   reviewed here.
7. **Material not carried over.** The public tree leaves out internal working material:
   `docs/sessions/`, `docs/tasks/`, `docs/planning/`, `openwiki/`, `docs/sources/`,
   `docs/evaluation/`, `docs/knowledge-workflow.md`, the RVL-CDIP fetcher
   (`corpus/external/fetch_rvl_cdip.py`, whose source documents carry no open license) and its
   test, and the OpenWiki sections of AGENTS.md and CLAUDE.md. `corpus/` keeps only the
   synthetic fixtures and measurements that the tests and CI use (case labels and generators,
   the test pack, the scan simulation, and the OCR, orientation, text-layer, and zone
   measurements); the model-evaluation tooling (campaigns, model clients and harnesses,
   boundary producers and scorers, the capture suite), the pilot and dataset tools, their
   tests, and the dependency groups only they used (`corpus`, `external`, `onnx`) stay in the
   archive. Links to the private
   repositories and their project board were removed together with the references they
   carried. Host names, private network addresses, the deployment stack, and tenant details
   were removed; [ADR 0004](0004-pilot-operating-profile.md) is condensed accordingly.
   Synthetic test content that looked like real personal data (names, addresses with real
   postcodes, identifiers in valid formats, a checksum-valid IBAN, phone numbers with real area
   codes, e-mail domains that can exist) now uses reserved or clearly invented values.

## Consequences

- Issue numbers that remain in code comments and ADR headings (`#N`) refer to the archive's
  tracker and cannot be resolved publicly; new work is tracked in the public repository.
- Security reports go through GitHub private vulnerability reporting ([SECURITY.md](../../SECURITY.md)).
- External pull requests are not accepted yet ([CONTRIBUTING](../../CONTRIBUTING.md)).
- ADR 0002's CI amendments describe the archive's self-hosted runner; the public repository
  records its move to GitHub-hosted runners as a further amendment there.

## Amendment 2026-12-07: Iceshelf Capture

On 2026-12-07 the owner renamed the product from `meles-scan` to Iceshelf Capture and the
organization from `meles-labs` to `blackpenguin-labs` (organization BlackPenguin; the host
product is Iceshelf). The names in decisions 2, 3, and 5 replace the ones recorded on
2026-12-06: distribution `meles-scan`, import package `meles_scan`, command `meles-scan`,
environment prefix `MELES_SCAN_`, internal names `meles-scan-*`, and the repository
`meles-labs/meles-scan`. This record moved from `0006-public-release-as-meles-scan.md` to its
current file name. With the rename, the names table in decision 2 gained the
`SMARTPAPER_CAPTURE_` prefix, the prose row, and the exact list of internal names (no seccomp
profile or worker label ever carried an `spcap` name), and decision 2 gained the paragraph on
persisted names and renamed probe files. All other decisions, including the version `0.2.0a1`,
are unchanged.
