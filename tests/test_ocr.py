"""Synthetic OCR contracts, including negative controls. Defaults need only German data."""

import io

import pikepdf
import pypdfium2 as pdfium
import pytest
from deskew_fixtures import center_block, image_page
from pydantic import ValidationError

from corpus.scansim import Distortion, simulate
from corpus.testpack import build
from iceshelf_capture import recognition
from iceshelf_capture.errors import CaptureError, IsolationError
from iceshelf_capture.models_recognition import OCRRules, RecognitionProfile
from iceshelf_capture.native_ocr import classify
from iceshelf_capture.native_raster import resolve_boxes
from iceshelf_capture.ocr_data import language_data
from iceshelf_capture.publication import sha256

pytestmark = pytest.mark.tessdata


def profile(**kwargs):
    return RecognitionProfile(
        name="ocr-test", revision=1, dpi=200, ocr=OCRRules(languages=("deu",), **kwargs)
    )


def single(data, number=5):
    with pikepdf.open(io.BytesIO(data)) as pdf:
        for index in reversed(range(len(pdf.pages))):
            if index != number - 1:
                del pdf.pages[index]
        output = io.BytesIO()
        pdf.save(output)
        return output.getvalue()


@pytest.fixture
def ocr_source(tmp_path):
    data, _ = build()
    path = tmp_path / "scan.pdf"
    path.write_bytes(simulate(single(data), [Distortion()]))
    return path


def text_source(result):
    return next(o for o in result.observations if o.kind == "text_source")


def test_scan_lines_provenance_and_original(ocr_source):
    before = ocr_source.read_bytes()
    result = recognition.recognize_pdf(ocr_source, profile())
    source = text_source(result)
    assert source.text_source.page_class == "scanned"
    assert source.text_source.character_count == 0
    assert source.text_source.image_coverage > 0.99
    assert source.text_source.status == "complete"
    lines = [o for o in result.observations if o.kind == "ocr_text"]
    assert len(lines) >= 5
    assert any("2026" in o.value for o in lines)
    assert all(o.location and o.raster and 0 <= o.confidence <= 1 for o in lines)
    assert source.engine.name == "tesseract"
    assert source.engine.parameters["languages"] == "deu"
    assert source.engine.parameters["deu"] == language_data(("deu",))[1]["deu"]
    assert source.source_sha256 == sha256(before)
    assert ocr_source.read_bytes() == before


@pytest.mark.parametrize("kind", ["native", "hybrid", "empty"])
def test_classification_and_policy(tmp_path, kind):
    data, _ = build()
    native = single(data)
    if kind == "hybrid":
        scan = simulate(native, [Distortion()])
        with pikepdf.open(io.BytesIO(scan)) as pdf, pikepdf.open(io.BytesIO(native)) as layer:
            pdf.pages[0].add_overlay(layer.pages[0])
            output = io.BytesIO()
            pdf.save(output)
            native = output.getvalue()
    elif kind == "empty":
        with pikepdf.Pdf.new() as pdf:
            pdf.add_blank_page()
            output = io.BytesIO()
            pdf.save(output)
            native = output.getvalue()
    path = tmp_path / "page.pdf"
    path.write_bytes(native)
    default = recognition.recognize_pdf(path, profile())
    source = text_source(default)
    assert source.text_source.page_class == kind
    assert source.text_source.decision == "text_layer"
    assert source.text_source.status == "not_required"
    assert not any(o.kind == "ocr_text" for o in default.observations)
    selected = recognition.recognize_pdf(path, profile(pages="all"))
    assert text_source(selected).text_source.decision == "ocr"
    if kind == "hybrid":
        selected = recognition.recognize_pdf(path, profile(pages="scanned_and_hybrid"))
        assert text_source(selected).text_source.status == "complete"
        assert any(o.kind == "ocr_text" for o in selected.observations)


def test_missing_language_is_error(ocr_source):
    rules = OCRRules(languages=("nonexistent",))
    with pytest.raises(IsolationError, match="Requested OCR language data is missing"):
        recognition.recognize_pdf(ocr_source, profile().model_copy(update={"ocr": rules}))


def test_english_when_installed(ocr_source):
    # The module's tessdata marker guarantees deu and eng (#110).
    rules = OCRRules(languages=("deu", "eng"))
    result = recognition.recognize_pdf(ocr_source, profile().model_copy(update={"ocr": rules}))
    assert "eng" in text_source(result).engine.parameters


def test_low_confidence_is_reviewed(ocr_source):
    low = recognition.recognize_pdf(ocr_source, profile(min_confidence=1))
    assert any("OCR line below minimum confidence" in o.review for o in low.observations)
    permissive = recognition.recognize_pdf(ocr_source, profile(min_confidence=0))
    assert not any("OCR line below minimum confidence" in o.review for o in permissive.observations)


@pytest.mark.parametrize("code", ["WORKER_TIMEOUT", "RESOURCE_LIMIT"])
def test_retry_incomplete_and_resume(ocr_source, tmp_path, monkeypatch, code):
    with pikepdf.open(ocr_source) as pdf:
        pdf.pages.append(pdf.pages[0])
        output = io.BytesIO()
        pdf.save(output)
    multi = tmp_path / "two.pdf"
    multi.write_bytes(output.getvalue())
    run = recognition.run_worker
    calls = []

    def fail(request, **kwargs):
        if request.operation == "recognize":
            calls.append(request.pages)
            if len(request.pages) > 1 or request.pages == (1,):
                raise IsolationError(code)
        return run(request, **kwargs)

    monkeypatch.setattr(recognition, "run_worker", fail)
    store = tmp_path / "store"
    result = recognition.recognize_pdf(multi, profile(), store=store)
    assert calls == [(1, 2), (1,), (2,)]
    sources = [o for o in result.observations if o.kind == "text_source"]
    assert [o.text_source.status for o in sources] == ["incomplete", "complete"]
    assert sources[0].review == (code,)
    calls.clear()

    def recover(request, **kwargs):
        if request.operation == "recognize":
            calls.append(request.pages)
        return run(request, **kwargs)

    monkeypatch.setattr(recognition, "run_worker", recover)
    resumed = recognition.recognize_pdf(multi, profile(), store=store)
    assert calls == [(1,)]
    assert all(o.text_source.status == "complete" for o in resumed.observations if o.text_source)
    calls.clear()
    assert recognition.recognize_pdf(multi, profile(), store=store) == resumed
    assert calls == []  # negative control: metadata/inventory run, OCR never does
    recognition.recognize_pdf(multi, profile(min_confidence=0), store=store)
    assert calls == [(1, 2)]  # changed profile invalidates reuse


def test_other_errors_not_swallowed(ocr_source, monkeypatch):
    run = recognition.run_worker

    def crash(request, **kwargs):
        if request.operation == "recognize":
            raise IsolationError("WORKER_CRASH")
        return run(request, **kwargs)

    monkeypatch.setattr(recognition, "run_worker", crash)
    with pytest.raises(IsolationError, match="WORKER_CRASH"):
        recognition.recognize_pdf(ocr_source, profile())


def test_profile_validation():
    for languages in [(), ("../deu",), ("deu",) * 5, ("deu", "deu")]:
        with pytest.raises(ValidationError):
            OCRRules(languages=languages)
    assert profile().ocr.pages == "scanned"


def scanned_with_crop(crop):
    """A full-page scanned page (200 x 300 pt) whose CropBox is ``crop`` (#19)."""
    data = image_page(lambda image: center_block(image, size=30), page=(200.0, 300.0), dpi=72)
    with pikepdf.open(io.BytesIO(data)) as pdf:
        pdf.pages[0].cropbox = crop
        buffer = io.BytesIO()
        pdf.save(buffer)
    return buffer.getvalue()


@pytest.mark.parametrize(
    "crop",
    [
        (-100.0, -100.0, 300.0, 400.0),
        (30.0, 45.0, 430.0, 545.0),
        (20.0, 30.0, 180.0, 270.0),
    ],
    ids=["enclosing", "partial", "contained"],
)
def test_classify_measures_coverage_over_the_visible_intersection(crop):
    """PDFium displays only CropBox ∩ MediaBox, so coverage uses that visible area.

    The image covers the whole MediaBox, so the whole visible region: scanned with
    coverage 1. The raw CropBox area underestimates the coverage of the enclosing and
    partially overlapping crops below 0.5 and would misclassify the page as empty,
    changing the OCR decision (#19).
    """
    data = scanned_with_crop(crop)
    with pdfium.PdfDocument(data) as document:
        kind, count, coverage = classify(document, 1, boxes=resolve_boxes(data, (1,))[1])
    assert (kind, count) == ("scanned", 0)
    assert coverage == pytest.approx(1.0)


@pytest.mark.parametrize(
    "crop",
    [(500.0, 500.0, 600.0, 600.0), (450.0, 0.0, 700.0, 500.0), (50.0, 50.0, 50.0, 50.0)],
    ids=["enclosed", "right", "degenerate"],
)
def test_classify_rejects_a_page_with_no_visible_intersection(crop):
    """A page with an empty visible region is an explicit error, not a crash."""
    data = scanned_with_crop(crop)
    with pdfium.PdfDocument(data) as document:
        with pytest.raises(CaptureError, match="no visible intersection"):
            classify(document, 1, boxes=resolve_boxes(data, (1,))[1])
