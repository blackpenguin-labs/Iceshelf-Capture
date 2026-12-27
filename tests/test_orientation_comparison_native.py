"""An uncertain OSD result is decided by reading the page in both directions (#85)."""

import io

import pikepdf
import pytest

from corpus.eval_orientation import rotated
from corpus.orientation_pages import pages
from corpus.scansim import Distortion, simulate
from iceshelf_capture import recognition
from iceshelf_capture.errors import IsolationError
from iceshelf_capture.models_recognition import (
    GeometryRules,
    OCRRules,
    OrientationComparisonRules,
    RecognitionProfile,
)
from iceshelf_capture.orientation_comparison import STOPPED
from iceshelf_capture.proposals import propose
from iceshelf_capture.recognition import _check_shape
from iceshelf_capture.worker_protocol import WorkerRequest

pytestmark = pytest.mark.tessdata


def profile(*, compare=True, pages="scanned", **geometry):
    return RecognitionProfile(
        name="comparison",
        revision=1,
        dpi=200,
        ocr=OCRRules(languages=("deu",), pages=pages),
        geometry=GeometryRules(
            ocr_comparison=OrientationComparisonRules() if compare else None, **geometry
        ),
    )


def scan(tmp_path, kind, rotation=0):
    path = tmp_path / f"{kind}-{rotation}.pdf"
    path.write_bytes(rotated(simulate(pages([kind]), [Distortion(skew_degrees=1)]), rotation))
    return path


def find(result, kind):
    return next(o for o in result.observations if o.kind == kind)


def text(result):
    return [o.value for o in result.observations if o.kind == "ocr_text"]


@pytest.fixture
def passes(monkeypatch):
    """The page readings of an in-process job, as sizes of the raster that OCR received."""
    from iceshelf_capture.native_tesseract import Tesseract

    calls, read = [], Tesseract.read

    def track(self, image, dpi, *, zone=False):
        calls.append(image.size)
        return read(self, image, dpi, zone=zone)

    monkeypatch.setattr(Tesseract, "read", track)
    return calls


def in_process(path, policy):
    from iceshelf_capture.native_recognition import recognize

    return recognize(
        WorkerRequest(
            operation="recognize",
            input_path=str(path),
            profile=policy,
            pages=(1,),
            compare_orientation=policy.geometry.ocr_comparison is not None,
        )
    )


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_an_uncertain_receipt_is_decided_in_every_direction(tmp_path, rotation):
    path, policy = scan(tmp_path, "receipt", rotation), profile()
    result = recognition.recognize_pdf(path, policy)
    correction = (-rotation) % 360
    orientation = find(result, "orientation")
    assert orientation.orientation_confidence < 10  # OSD alone does not decide this page
    assert orientation.orientation_comparison.orientation_degrees == correction
    assert not orientation.review
    assert find(result, "text_source").text_source.orientation_applied == correction
    assert any("SUMME" in line for line in text(result))
    skew = find(result, "skew")
    assert skew.skew_degrees == pytest.approx(1, abs=0.4) and not skew.review
    proposal = propose([path], [result], policy)
    assert (
        proposal.layout.outputs[0].pages[0].startswith(f"1:1@{correction}" if correction else "1:1")
    )
    assert not any(o.reason == "uncertain_orientation" for o in (*proposal.review,))
    # Without the option the same page stays uncertain.
    before = find(recognition.recognize_pdf(path, profile(compare=False)), "orientation")
    assert before.review and before.orientation_comparison is None


def test_a_certain_page_is_read_once(tmp_path, passes):
    result = in_process(scan(tmp_path, "letter", 180), profile())
    assert find(result, "orientation").orientation_confidence >= 10
    assert find(result, "orientation").orientation_comparison is None
    assert len(passes) == 1


@pytest.mark.parametrize("rotation, readings", [(0, 2), (180, 2), (90, 3), (270, 3)])
def test_the_winning_reading_is_the_page_text(tmp_path, passes, rotation, readings):
    path = scan(tmp_path, "receipt", rotation)
    result = in_process(path, profile())
    assert len(passes) == readings
    _check_shape(result, profile())
    # The same text and places as a page whose OSD result counts as certain.
    direct = in_process(path, profile(compare=False, min_orientation_confidence=0))
    assert [(o.value, o.location, o.confidence) for o in result.observations if o.value] == [
        (o.value, o.location, o.confidence) for o in direct.observations if o.value
    ]


@pytest.mark.parametrize("kind", ["blank", "word", "two-way"])
@pytest.mark.parametrize("rotation", [0, 90, 180])
def test_a_page_without_a_clear_difference_is_never_turned(tmp_path, kind, rotation):
    result = in_process(scan(tmp_path, kind, rotation), profile())
    _check_shape(result, profile())
    orientation = find(result, "orientation")
    assert orientation.orientation_comparison.orientation_degrees is None
    assert orientation.review
    assert find(result, "text_source").text_source.orientation_applied == 0
    assert find(result, "skew").skew_degrees is None


def test_a_page_that_ocr_does_not_read_is_not_compared(tmp_path, passes):
    path = tmp_path / "native.pdf"
    path.write_bytes(rotated(pages(["receipt"]), 180))
    result = in_process(path, profile())
    assert find(result, "text_source").text_source.decision == "text_layer"
    assert find(result, "orientation").orientation_comparison is None
    assert not passes
    _check_shape(result, profile())


@pytest.mark.parametrize("code", ["WORKER_TIMEOUT", "RESOURCE_LIMIT"])
def test_a_comparison_over_the_limits_keeps_the_page_text(tmp_path, monkeypatch, code):
    path, store = scan(tmp_path, "receipt", 180), tmp_path / "store"
    run, calls = recognition.run_worker, []

    def limited(request, **kwargs):
        if request.operation == "recognize":
            calls.append(request.compare_orientation)
            if request.compare_orientation:
                raise IsolationError(code)
        return run(request, **kwargs)

    monkeypatch.setattr(recognition, "run_worker", limited)
    result = recognition.recognize_pdf(path, profile(), store=store)
    assert calls == [True, False]
    assert STOPPED in find(result, "orientation").review
    assert find(result, "orientation").orientation_comparison is None
    assert find(result, "text_source").text_source.status == "complete"
    # The result is not reused, so a later run on a faster host can decide the page.
    monkeypatch.setattr(recognition, "run_worker", run)
    again = recognition.recognize_pdf(path, profile(), store=store)
    assert find(again, "orientation").orientation_comparison.orientation_degrees == 180


def test_a_worker_may_not_skip_a_requested_comparison(tmp_path, monkeypatch):
    path, run = scan(tmp_path, "receipt", 180), recognition.run_worker

    def skipping(request, **kwargs):
        return run(request.model_copy(update={"compare_orientation": False}), **kwargs)

    monkeypatch.setattr(recognition, "run_worker", skipping)
    with pytest.raises(IsolationError, match="WORKER_PROTOCOL"):
        recognition.recognize_pdf(path, profile())


def test_a_forged_cache_entry_is_recomputed(tmp_path, monkeypatch):
    path, store = scan(tmp_path, "receipt", 180), tmp_path / "store"
    result = recognition.recognize_pdf(path, profile(), store=store)
    item = find(result, "orientation")
    forged = item.model_copy(
        update={
            "orientation_comparison": item.orientation_comparison.model_copy(
                update={"orientation_degrees": 0}
            )
        }
    )
    cached = result.model_copy(
        update={"observations": tuple(forged if o is item else o for o in result.observations)}
    )
    run, calls = recognition.run_worker, []

    def track(request, **kwargs):
        calls.append(request.operation)
        return run(request, **kwargs)

    monkeypatch.setattr(recognition, "run_worker", track)
    assert recognition.recognize_pdf(path, profile(), store=store) == result
    assert "recognize" not in calls
    monkeypatch.setattr(recognition, "load_page", lambda *args: cached)
    assert recognition.recognize_pdf(path, profile(), store=store) == result
    assert "recognize" in calls


def test_compared_pages_get_a_job_of_their_own(tmp_path, monkeypatch):
    path = tmp_path / "two.pdf"
    with pikepdf.open(io.BytesIO(simulate(pages(["receipt", "short"]), [Distortion()]))) as pdf:
        pdf.save(path)
    run, jobs = recognition.run_worker, []

    def track(request, **kwargs):
        if request.operation == "recognize":
            jobs.append(request.pages)
        return run(request, **kwargs)

    monkeypatch.setattr(recognition, "run_worker", track)
    recognition.recognize_pdf(path, profile())
    assert jobs == [(1,), (2,)]
    jobs.clear()
    recognition.recognize_pdf(path, profile(compare=False))
    assert jobs == [(1, 2)]


@pytest.mark.parametrize(
    "fields",
    [
        {"operation": "recognize", "profile": profile(compare=False), "pages": (1,)},
        {"operation": "ocr_info", "profile": profile()},
        {"operation": "inventory"},
    ],
)
def test_only_a_recognition_with_the_option_requests_a_comparison(fields):
    with pytest.raises(ValueError):
        WorkerRequest(input_path="scan.pdf", compare_orientation=True, **fields)
