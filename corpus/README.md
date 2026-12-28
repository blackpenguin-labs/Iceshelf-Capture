# Synthetic test corpus

Synthetic, shareable fixtures for the tests and CI of the processing core: labeled cases, a
printable test pack, a deterministic scan simulation, and the OCR, orientation, text-layer, and
zone measurements that the tests and CI run on them. Real documents never enter Git. The
model-evaluation and pilot tooling of the predecessor project is not part of this repository
([ADR 0006](../docs/decisions/0006-public-release-as-iceshelf-capture.md)).

## Layout

| Path | Purpose |
| --- | --- |
| `synthetic/cases.json` | Versioned label file, schema `corpus-labels/1` |
| `labels.py` | Strict Pydantic models and validation for `corpus-labels/1` |
| `generate.py` | Deterministic case generators and the `python -m corpus.generate` CLI |
| `testpack.py` | Printable test pack and its `testpack-labels/1` truth |
| `scansim.py` | Deterministic scan simulation |
| `eval_ocr.py` | OCR measurement on the test pack; CI runs it as a regression gate |
| `eval_orientation.py`, `eval_skew.py`, `eval_textlayer.py`, `eval_quarter_textlayer.py`, `eval_zones.py` | Orientation, skew, text-layer, and zone measurements; the tests reuse their sheets and checks |
| `profiles/` | Recognition profiles of the test pack (`testpack-form.json`, `testpack-orientation.json`) and an example `blank-policy/1` (`blank-policy.json`) |

Generated case PDFs are write-once artifacts (`*.pdf` is git-ignored). Regenerate them
into a throwaway directory; do not commit them.

## Label schema `corpus-labels/1`

Each case in `synthetic/cases.json` declares:

- `case_id`: unique, `kebab-case` (also the generated file name `<case_id>.pdf`).
- `split`: `dev` or `test`. Splits are separated by **series/template** (`series` field),
  never by picking random pages out of one document.
- `series`: the template/series a case belongs to; one series never appears in both splits.
- `profile`: the input profile class (see below).
- `generator`: name of a generator function in `generate.py`.
- `pages`: one entry per source page, 1-based and contiguous: `text` (the marker that
  independent text extraction must find; printable ASCII without `(`, `)`, or `\`; `null`
  means the page must have **no** extractable text, i.e. a blank page; on raster pages a
  blank page is a near-white scan), `rotation_clockwise` (0/90/180/270), `disposition`
  (`keep` or `exclude`), and `reason` (mandatory, non-empty, and at most 500 characters for
  every exclusion; forbidden on kept pages).
- `expected_output_order`: 1-based source page numbers of the kept pages, in output order.
  Must contain exactly the kept pages, without repeats.
- `documents`: document boundaries as lists of 1-based source page numbers (the kept pages
  of each output document). Ascending, non-empty; every kept page belongs to exactly one
  document.
- `fields` (optional): selected text/field values expected on a kept page: `name`, `value`,
  `page_number`; the test checks that the value appears in that page's extracted text.

`labels.py` enforces these invariants with strict, frozen Pydantic models
(`extra="forbid"`, like `src/iceshelf_capture/models.py`). The tests in
`tests/test_corpus.py` additionally verify the generated PDFs against the labels
with PDFium (page count, text markers, rotations) and that broken labels are rejected.

## Document classes and input profiles

Synthetic classes used so far (profile values in `cases.json`):

- `clean-digital` — born-digital PDF pages with a text layer (also covers form-like
  field references).
- `scanned-raster` — scanned-like pages: a generated grayscale raster image with an
  optional text marker (searchable-scan stand-in). A page without a marker is a near-white
  raster (pixel values 245–251), like a blank sheet from a scanner. OCR labels for
  text-bearing rasters without a text layer are a later extension.
- `mixed-rotation` — pages whose `/Rotate` values differ within one batch (0/90/180/270).
- `blank-page` — a page with no extractable text and no content; expected to be excluded.
- `separator-page` — a printed separator sheet dividing two documents; expected to be
  excluded from the derivative, with document boundaries before and after it.
- multi-document batches — one input containing several documents (see
  `separator-two-documents`).

## Output profiles

For every case the expected derivative consists of the kept pages only, in
`expected_output_order`, with the originals left untouched. Dispositions and order follow
the vocabulary shared with the processing core: a page disposition is `keep` or `exclude`,
every exclusion carries a non-empty `reason`, and output order is a list of 1-based source
page numbers. Later output profiles (per-document files) extend this without changing the
disposition vocabulary. There is no PDF/A profile ([PDF/A](../docs/pdf-support.md#pdfa)).

## Supported limits

Matching the current core (`src/iceshelf_capture/core.py`): one **unencrypted** PDF
input, at most 128 MiB and 1000 pages. Corpus cases stay far below these limits; cases
exceeding them are out of scope until the core changes.

## Printable test pack

Real scans rarely contain codes, separator sheets, form zones, or controlled skew.
`python -m corpus.testpack OUTPUT_DIR` writes `testpack-v2.pdf` (six A4 sheets) and
`testpack-v2.json` (`testpack-labels/1`). The sheets are:

1. a separator sheet: QR and Code 128 with `SPCAP:SEP:v2`;
2. matrix codes: QR and Data Matrix at module sizes of 0.33, 0.5, and 1.0 mm, plus one low-contrast QR;
3. linear codes: Code 128, EAN-13, and Code 39;
4. a German invoice form with six known field values;
5. German OCR reference text with umlauts and digits at 12, 10, and 8 pt;
6. margin notes 2–3 mm from the page edges plus a mid-page stamp (#12b).

Every sheet has four corner anchors. Their scanned positions give the true skew of the sheet.
The labels store every code value and box, zone, text line, and anchor in `page-points/1`.
A test decodes all codes from a 300-DPI render and checks them against their labels.

Printed and scanned copies of the sheets are scans like any other: keep them out of Git.

## Scan simulation

`python -m corpus.scansim INPUT.pdf OUTPUT.pdf [--skew DEG] [--seed N] ...` stands in for printed
and scanned sheets. Each page is rendered at 300 DPI in grayscale, then skewed, shifted,
blurred, noised, reduced in contrast, and JPEG compressed, and written back as an image-only A4
page. `Distortion.map` maps template `page-points/1` to the simulated page, so the test-pack
labels (code boxes, anchors, zones) stay usable as expected values.

## Synthetic classical OCR measurement (#11a)

Run `uv run --no-sync python -m corpus.eval_ocr`. It generates only synthetic scratch PDFs,
recognizes sheet 5 with `profiles/testpack-orientation.json` (German data only, with orientation
and skew), and prints aggregate CER, word recall, completeness and measured page classes.
The worker uses strict isolation by default. Install the system Tesseract 5 library and German
traineddata first; CI/container provisioning also installs English. Local English tests skip
only if the data is absent; `ICESHELF_CAPTURE_REQUIRE_TESSDATA=deu,eng` makes missing data a failure.

CER is Levenshtein distance on case-sensitive, whitespace-normalized text divided by reference
length, preserving the engine's line reading order. Word recall is case-insensitive Unicode
word-token multiset intersection divided by reference token count. The reference lines are
sorted by labeled baseline (the footer was drawn first, but is read last). Recall alone cannot
prove order or precision; CER and explicit form-zone field tests complement it. Original hashes
are checked before and after recognition. Page-class tests also cover hybrid and empty pages.

Initial local Tesseract 5.5.3 measurements at 300 DPI: clean CER 0.0058 / recall 0.9873; mild
(1° skew, blur 0.3 px, noise 5, JPEG 80) CER 0.0058 / recall 1.0000. Regression gates are
CER ≤ 0.02 and recall ≥ 0.95 for these two controlled scenarios, leaving margin for distro
engine/data differences. Shift, 3° skew, upside-down and harsh scans report measurements and
require completed processing and the right class, not good OCR. Since #12a the upside-down
scenario uses a `geometry` profile, is recognized upright, and is gated like clean and mild
(CER 0.0078 after the turn); high recall can hide poor reading order. The harsh
scenario (4° skew, blur 1 px, noise 20, contrast 0.65, JPEG 50) initially measured CER 0.4327 /
recall 0.9494.
These are regression measurements on known synthetic material, not held-out quality claims or
a verbatim guarantee. Real-scan quality remains owner-controlled future evaluation.


## Orientation, text layer, and zones

- `python -m corpus.eval_orientation` calibrates OSD confidence and clockwise skew on synthetic
  OCR sheets. It also runs the OCR comparison on receipts, tables of numbers, short texts and
  letters, and on pages that show no direction (blank, one word, characters that read both
  ways), each in all four directions. `wrong_turns` lists every wrong turn of the
  comparison; one is enough to fail, and so is an entry in `not_compared`, a
  page that lost its comparison to the worker limits. `wrong_osd_results` lists certain but wrong OSD results on
  the same pages; the comparison profile never applies them. It takes about two minutes.
- `python -m corpus.eval_skew` turns six page kinds, clean and noisy, by known angles from −10° to
  10° and counts right, imprecise, wrong, hidden (a turned page reported as level), and not measured
  skews. An angle beyond the profile maximum, which blocks a proposal, is judged like every other
  angle. A wrong or hidden one fails, and so does a page with three or more full lines that is not
  measured (about 3 minutes).
- `python -m corpus.eval_textlayer` runs a searchable-PDF sheet end to end through the CLI and
  checks it with independent extraction and 150-DPI pixels; `eval_quarter_textlayer` covers
  content quarter-turns without `/Rotate`.
- `python -m corpus.eval_zones [OUTPUT_DIR]` checks zone recognition against the test-pack
  truth: the form sheet must register, digitally and under simulated scans, and the other
  sheets must be rejected by the form profile before any zone is read.

## Split policy

- **dev split**: used to develop and tune rules and later models; includes the original
  3-page sample from [examples/make_sample.py](../examples/make_sample.py) and the
  failure-style cases (blank page, separator page, mixed rotation, two-document batch).
- **test split**: untouched evaluation set (`scan-*`, `clean-form-fields` series).
- Splits are separated by template/series: a series never appears in both. Never split a
  single scanned series randomly by page; random page splits leak between dev and test.

## How to add a case

1. Pick or define a `series` and decide its single split (`dev` or `test`).
2. Add a case entry to `synthetic/cases.json`: label every page explicitly
   (`text` marker or `null`, `rotation_clockwise`, `disposition`, `reason` for exclusions),
   `expected_output_order`, and `documents`.
3. Reuse a generator from `generate.py` (`clean_text_pages`, `raster_scan_pages`) or add a
   deterministic pikepdf-only generator with `deterministic_id=True` and register it in
   `GENERATORS`.
4. Generate and verify:

   ```bash
   uv run python -m corpus.generate /tmp/corpus-out
   uv run --no-sync pytest tests/test_corpus.py
   ```

5. Keep every file under 500 lines; split modules if needed.
