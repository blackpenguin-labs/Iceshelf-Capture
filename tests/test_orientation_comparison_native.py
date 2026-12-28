"""An uncertain OSD result is decided by reading the page in both directions (#85)."""

import io
from types import SimpleNamespace

import pikepdf
import pytest

from corpus.eval_orientation import rotated
from corpus.orientation_pages import pages
from corpus.scansim import Distortion, simulate
from iceshelf_capture import recognition, textlayer_planning
from iceshelf_capture.errors import CaptureError, IsolationError
from iceshelf_capture.models_observation import Engine
from iceshelf_capture.models_recognition import (
    AnchorSpec,
    GeometryRules,
    OCRRules,
    OrientationComparisonRules,
    RecognitionProfile,
    ZoneSpec,
    ZoneTemplate,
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


def in_process(path, policy, *, compare=True):
    from iceshelf_capture.native_recognition import recognize

    return recognize(
        WorkerRequest(
            operation="recognize",
            input_path=str(path),
            profile=policy,
            pages=(1,),
            compare_orientation=compare and policy.geometry.ocr_comparison is not None,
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


@pytest.mark.parametrize("edge, compared", [(2**40, True), (2**41, False), (2**60, False)])
@pytest.mark.parametrize("stopped", [False, True])
def test_a_page_with_a_distant_mediabox_edge_is_recognized(tmp_path, edge, compared, stopped):
    path = scan(tmp_path, "receipt", 180)
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        page = pdf.pages[0]
        left, bottom, right, top = page.mediabox
        page.cropbox = [left, bottom, right, top]
        page.mediabox = [-edge, bottom, right, top]
        pdf.save(path)
    if stopped:
        result = in_process(path, profile(), compare=False)
        _check_shape(result, profile())
        assert (STOPPED in find(result, "orientation").review) == compared
        return
    result = recognition.recognize_pdf(path, profile())
    orientation = find(result, "orientation")
    assert (orientation.orientation_comparison is not None) == compared
    assert bool(orientation.review) != compared
    assert find(result, "text_source").text_source.orientation_applied == 180 * compared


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


def replaced(result, old, **changes):
    """The result with one observation changed, as a faulty worker or file would hold it."""
    items = (o.model_copy(update=changes) if o is old else o for o in result.observations)
    return result.model_copy(update={"observations": tuple(items)})


def answering(monkeypatch, change):
    """Let ``change(request, result)`` alter every successful recognition reply."""
    run = recognition.run_worker

    def altered(request, **kwargs):
        response = run(request, **kwargs)
        if request.operation != "recognize":
            return response
        return response.model_copy(update={"result": change(request, response.result)})

    monkeypatch.setattr(recognition, "run_worker", altered)


def test_a_successful_reply_may_not_call_the_page_incomplete(tmp_path, monkeypatch):
    path = scan(tmp_path, "receipt", 180)

    def incomplete(request, result):
        source = find(result, "text_source")
        unread = source.text_source.model_copy(
            update={"status": "incomplete", "orientation_applied": 0}
        )
        result = replaced(result, source, text_source=unread)
        orientation = find(result, "orientation")
        result = replaced(
            result, orientation, orientation_comparison=None, review=("OSD uncertain",)
        )
        return replaced(result, find(result, "skew"), skew_degrees=None, review=("unknown",))

    answering(monkeypatch, incomplete)
    with pytest.raises(IsolationError, match="WORKER_PROTOCOL"):
        recognition.recognize_pdf(path, profile())


def test_a_reply_without_a_requested_comparison_may_not_hold_one(tmp_path, monkeypatch):
    path, run = scan(tmp_path, "receipt", 180), recognition.run_worker
    compared = recognition.recognize_pdf(path, profile())
    assert find(compared, "orientation").orientation_comparison is not None

    def limited(request, **kwargs):
        if request.operation == "recognize" and request.compare_orientation:
            raise IsolationError("WORKER_TIMEOUT")
        return run(request, **kwargs)

    monkeypatch.setattr(recognition, "run_worker", limited)
    answering(monkeypatch, lambda request, result: compared)
    with pytest.raises(IsolationError, match="WORKER_PROTOCOL"):
        recognition.recognize_pdf(path, profile())


def test_a_reading_beyond_the_output_bound_decides_nothing(tmp_path, monkeypatch):
    from iceshelf_capture import native_tesseract

    path, policy = scan(tmp_path, "receipt", 180), profile()
    lines = len(text(in_process(path, policy)))
    monkeypatch.setattr(native_tesseract, "MAX_LINES", lines - 2)
    result = in_process(path, policy)
    _check_shape(result, policy)
    orientation = find(result, "orientation")
    assert any(reading.truncated for reading in orientation.orientation_comparison.readings)
    assert orientation.orientation_comparison.orientation_degrees is None and orientation.review
    assert find(result, "text_source").text_source.orientation_applied == 0


def stored_observations(tmp_path, result, policy):
    """What the text-layer plan reads from a stored set."""
    source = SimpleNamespace(sha256=result.source_sha256, page_count=1)
    manifest = SimpleNamespace(inputs=[SimpleNamespace(source=source)])
    stored = tmp_path / "observations.json"
    stored.write_text(result.model_dump_json())
    return textlayer_planning.observations([stored], manifest, (policy,))


def test_a_text_layer_plan_checks_the_comparison_of_its_observations(tmp_path):
    path, policy = scan(tmp_path, "receipt", 180), profile()
    result = recognition.recognize_pdf(path, policy)
    bound, pages = stored_observations(tmp_path, result, policy)
    assert len(bound) == len(pages) == 1
    line, orientation = find(result, "ocr_text"), find(result, "orientation")
    for forged in (
        replaced(result, line, confidence=line.confidence / 2),
        replaced(result, orientation, orientation_comparison=None),
    ):
        with pytest.raises(CaptureError, match="Orientation evidence"):
            stored_observations(tmp_path, forged, policy)


@pytest.mark.parametrize("code", ["WORKER_TIMEOUT", "RESOURCE_LIMIT"])
def test_an_incomplete_page_passes_only_as_the_parent_records_it(tmp_path, monkeypatch, code):
    path, run = scan(tmp_path, "receipt", 180), recognition.run_worker
    # Such a page has no zone results either.
    anchors = tuple(
        AnchorSpec(name=f"a{x}", kind="mark", position=(x, 50), mark_size=20) for x in (50, 300)
    )
    template = ZoneTemplate(
        page_size=(400, 400),
        anchors=anchors,
        zones=(ZoneSpec(name="field", box=(60, 60, 200, 80), source="ocr"),),
    )
    policy = profile().model_copy(update={"zones": template})
    complete = recognition.recognize_pdf(path, policy)

    def limited(request, **kwargs):
        if request.operation == "recognize":
            raise IsolationError(code)
        return run(request, **kwargs)

    monkeypatch.setattr(recognition, "run_worker", limited)
    result = recognition.recognize_pdf(path, policy)
    monkeypatch.setattr(recognition, "run_worker", run)
    # The set is stored and read again, as a host does it.
    result = type(result).model_validate_json(result.model_dump_json())
    source, orientation = find(result, "text_source"), find(result, "orientation")
    assert source.text_source.status == "incomplete"
    proposal = propose([path], [result], policy)
    assert not [each for each in proposal.actions if each.operation == "rotate"]
    assert "uncertain_orientation" in {each.reason for each in proposal.notices}
    stored_observations(tmp_path, result, policy)

    done, read = find(complete, "text_source"), find(complete, "ocr_text")
    measured = find(complete, "orientation")
    assert done.text_source.orientation_applied == 180
    unfinished = done.text_source.model_copy(update={"status": "incomplete"})
    without = replaced(complete, measured, orientation_comparison=None, review=(code,))
    turned = source.text_source.model_copy(update={"orientation_applied": 180})
    for forged in (
        # A page that was read, declared incomplete to get rid of its comparison.
        replaced(without, done, text_source=unfinished),
        result.model_copy(update={"observations": (*result.observations, read)}),
        result.model_copy(update={"observations": (*result.observations, source)}),
        replaced(result, source, text_source=turned),
        replaced(result, source, review=()),
        replaced(result, orientation, review=("another reason",)),
        replaced(result, orientation, orientation_degrees=180, orientation_confidence=20.0),
        replaced(result, orientation, engine=Engine(name="x", version="1")),
        result.model_copy(
            update={
                "observations": tuple(
                    each.model_copy(update={"engine": Engine(name="x", version="1")})
                    for each in result.observations
                )
            }
        ),
        result.model_copy(update={"observations": (source,)}),
    ):
        with pytest.raises(CaptureError, match="Orientation evidence"):
            propose([path], [forged], policy)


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
