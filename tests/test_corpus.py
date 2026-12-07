"""Validate the synthetic corpus labels and the generated case PDFs with PDFium."""

import copy
import json
import subprocess
import sys
from pathlib import Path

import pikepdf
import pypdfium2 as pdfium
import pytest
from pydantic import ValidationError

from corpus.generate import (
    CASES_PATH,
    GENERATORS,
    generate_case_bytes,
    load_cases,
    main,
    write_case_pdf,
)
from corpus.labels import CorpusCase, CorpusLabels

ROOT = Path(__file__).resolve().parents[1]
LABELS = load_cases()
RAW = json.loads(CASES_PATH.read_bytes())


def read_pages(path: Path) -> list[tuple[str, int]]:
    """Independent read-back of extracted text and effective rotation per page."""
    records = []
    with pdfium.PdfDocument(path) as pdf:
        for index in range(len(pdf)):
            page = pdf[index]
            try:
                text_page = page.get_textpage()
                try:
                    text = text_page.get_text_range()
                finally:
                    text_page.close()
                records.append((text, page.get_rotation()))
            finally:
                page.close()
    return records


def expect_rejection(data: dict) -> None:
    with pytest.raises(ValidationError):
        CorpusLabels.model_validate_json(json.dumps(data))


def raw_case(data: dict, case_id: str) -> dict:
    return next(case for case in data["cases"] if case["case_id"] == case_id)


def test_labels_file_is_valid_and_split_by_series():
    assert LABELS.schema_version == "corpus-labels/1"
    assert 6 <= len(LABELS.cases) <= 10
    splits = {case.case_id: case.split for case in LABELS.cases}
    assert set(splits.values()) == {"dev", "test"}
    series_by_split: dict[str, set[str]] = {"dev": set(), "test": set()}
    for case in LABELS.cases:
        assert case.generator in GENERATORS
        series_by_split[case.split].add(case.series)
    assert not (series_by_split["dev"] & series_by_split["test"])
    sample = raw_case(RAW, "sample-three-pages")
    assert sample["generator"] == "sample_three_pages"
    assert any(case.profile == "scanned-raster" for case in LABELS.cases)


def test_every_disposition_vocabulary_and_documents_are_declared():
    for case in LABELS.cases:
        dispositions = [page.disposition for page in case.pages]
        assert set(dispositions) <= {"keep", "exclude"}
        assert all(page.reason for page in case.pages if page.disposition == "exclude")
        assert all(page.reason is None for page in case.pages if page.disposition == "keep")
        assert set(case.expected_output_order) == {
            page.page_number for page in case.pages if page.disposition == "keep"
        }


@pytest.mark.parametrize("case", LABELS.cases, ids=lambda case: case.case_id)
def test_generated_case_matches_labels(case, tmp_path):
    data = generate_case_bytes(case)
    assert data == generate_case_bytes(case)  # deterministic bytes
    path = tmp_path / f"{case.case_id}.pdf"
    path.write_bytes(data)
    records = read_pages(path)
    assert len(records) == len(case.pages)
    for (text, rotation), page in zip(records, case.pages, strict=True):
        assert rotation == page.rotation_clockwise
        if page.text is None:
            assert text.strip() == ""
        else:
            assert page.text in text
    for field in case.fields:
        assert field.value in records[field.page_number - 1][0]
    if case.generator == "raster_scan_pages":
        with pikepdf.open(path) as pdf:
            for pdf_page, page in zip(pdf.pages, case.pages, strict=True):
                pixels = pdf_page.obj.Resources.XObject.Im0.read_bytes()
                # A blank scan is near-white noise; marked pages use the full-range pattern.
                assert (min(pixels) >= 245) == (page.text is None)


def test_write_case_pdf_refuses_to_overwrite(tmp_path):
    case = LABELS.cases[0]
    path = write_case_pdf(case, tmp_path)
    before = path.read_bytes()
    with pytest.raises(FileExistsError):
        write_case_pdf(case, tmp_path)
    assert path.read_bytes() == before
    assert main([str(tmp_path)]) == 1
    assert path.read_bytes() == before


def test_cli_module_writes_all_cases_once(tmp_path):
    output = tmp_path / "cases"
    result = subprocess.run(
        [sys.executable, "-m", "corpus.generate", str(output)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    assert f"{len(LABELS.cases)} case PDFs" in result.stdout
    for case in LABELS.cases:
        assert (output / f"{case.case_id}.pdf").stat().st_size > 0
    rerun = subprocess.run(
        [sys.executable, "-m", "corpus.generate", str(output)],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert rerun.returncode == 1
    assert "Refusing to overwrite" in rerun.stderr


def test_exclusion_without_reason_is_rejected():
    data = copy.deepcopy(RAW)
    del raw_case(data, "blank-page-excluded")["pages"][1]["reason"]
    expect_rejection(data)


def test_kept_page_with_reason_is_rejected():
    data = copy.deepcopy(RAW)
    raw_case(data, "clean-letter-four-pages")["pages"][0]["reason"] = "Not needed"
    expect_rejection(data)


def test_overlapping_document_boundaries_are_rejected():
    data = copy.deepcopy(RAW)
    raw_case(data, "separator-two-documents")["documents"] = [[1, 2], [2, 4, 5]]
    expect_rejection(data)


def test_document_boundary_over_an_excluded_page_is_rejected():
    data = copy.deepcopy(RAW)
    raw_case(data, "blank-page-excluded")["documents"] = [[1, 2, 3]]
    expect_rejection(data)


def test_output_order_not_matching_kept_pages_is_rejected():
    data = copy.deepcopy(RAW)
    raw_case(data, "blank-page-excluded")["expected_output_order"] = [1, 2, 3]
    expect_rejection(data)


def test_non_contiguous_page_numbers_are_rejected():
    data = copy.deepcopy(RAW)
    raw_case(data, "clean-letter-four-pages")["pages"][1]["page_number"] = 9
    expect_rejection(data)


def test_duplicate_case_id_is_rejected():
    data = copy.deepcopy(RAW)
    data["cases"].append(copy.deepcopy(data["cases"][0]))
    expect_rejection(data)


def test_series_in_both_splits_is_rejected():
    data = copy.deepcopy(RAW)
    raw_case(data, "scan-simple-three-pages")["series"] = "letter-series"
    expect_rejection(data)


def test_unknown_generator_is_rejected_at_generation_time():
    data = copy.deepcopy(raw_case(RAW, "clean-letter-four-pages"))
    data["generator"] = "does_not_exist"
    case = CorpusCase.model_validate_json(json.dumps(data))
    with pytest.raises(KeyError, match="does_not_exist"):
        generate_case_bytes(case)


def test_document_boundaries_must_cover_every_kept_page():
    data = copy.deepcopy(RAW)
    raw_case(data, "separator-two-documents")["documents"] = [[1, 2]]
    expect_rejection(data)


def test_field_on_an_excluded_page_is_rejected():
    data = copy.deepcopy(RAW)
    raw_case(data, "blank-page-excluded")["fields"] = [
        {"name": "ghost", "value": "x", "page_number": 2}
    ]
    expect_rejection(data)


@pytest.mark.parametrize("marker", ["PAGE (1)", "back\\slash", "UMLAUT \u00c4"])
def test_unsafe_text_marker_is_rejected(marker):
    data = copy.deepcopy(RAW)
    raw_case(data, "clean-letter-four-pages")["pages"][0]["text"] = marker
    expect_rejection(data)


def test_overlong_reason_is_rejected():
    data = copy.deepcopy(RAW)
    raw_case(data, "blank-page-excluded")["pages"][1]["reason"] = "x" * 501
    expect_rejection(data)
