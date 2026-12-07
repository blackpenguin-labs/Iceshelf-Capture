"""Real OSD/layout calibration, profile gates, and upright OCR geometry regressions."""

import pikepdf
import pytest
from pydantic import ValidationError

from corpus.eval_orientation import rotated, sheet, sparse_sheet
from corpus.scansim import Distortion, simulate
from iceshelf_capture import recognition
from iceshelf_capture.errors import IsolationError
from iceshelf_capture.geometry import point_to_pixel
from iceshelf_capture.models_recognition import GeometryRules, OCRRules, RecognitionProfile
from iceshelf_capture.ocr_data import language_data
from iceshelf_capture.proposals import propose
from iceshelf_capture.recognition import _check_shape

pytestmark = pytest.mark.tessdata


def profile(*, ocr=False, **rules):
    return RecognitionProfile(
        name="orientation-test",
        revision=1,
        dpi=300,
        geometry=GeometryRules(**rules),
        ocr=OCRRules(languages=("deu",)) if ocr else None,
    )


@pytest.fixture(scope="module")
def scan():
    native, _ = sheet()
    return simulate(native, [Distortion()])


def find(result, kind):
    return next(o for o in result.observations if o.kind == kind)


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
@pytest.mark.parametrize("skew", [-2, 2])
def test_all_orientations_and_skew_sign(tmp_path, rotation, skew):
    native, _ = sheet()
    path = tmp_path / "scan.pdf"
    path.write_bytes(rotated(simulate(native, [Distortion(skew_degrees=skew)]), rotation))
    result = recognition.recognize_pdf(path, profile())
    orientation = find(result, "orientation")
    assert orientation.orientation_degrees == (-rotation) % 360
    assert orientation.orientation_confidence >= 10
    assert not orientation.review
    assert orientation.engine.parameters["osd"] == language_data(("osd",))[1]["osd"]
    measured = find(result, "skew")
    assert measured.skew_degrees == pytest.approx(skew, abs=0.3)
    assert not measured.review
    assert propose([path], [result], profile()).layout.outputs[0].pages == (
        f"1:1@{(-rotation) % 360}" if rotation else "1:1",
    )


def test_low_confidence_nonzero_blocks_proposal(tmp_path, scan):
    path = tmp_path / "turned.pdf"
    path.write_bytes(rotated(scan, 180))
    policy = profile(ocr=True, min_orientation_confidence=100)
    result = recognition.recognize_pdf(path, policy)
    orientation = find(result, "orientation")
    assert orientation.orientation_degrees == 180
    assert 0 < orientation.orientation_confidence < 100
    assert orientation.review
    assert find(result, "text_source").text_source.orientation_applied == 0
    assert find(result, "skew").skew_degrees is None
    proposed = propose([path], [result], policy)
    assert proposed.status == "review_required" and proposed.layout is None
    assert any(o.reason == "uncertain_orientation" for o in proposed.review)
    assert not any(o.operation == "rotate" for o in proposed.actions)


def test_sparse_confidence_uses_calibrated_default(tmp_path):
    native, _ = sheet()
    path = tmp_path / "sparse.pdf"
    path.write_bytes(simulate(sparse_sheet(native, 140), [Distortion(upside_down=True)]))
    result = recognition.recognize_pdf(path, profile())
    orientation = find(result, "orientation")
    assert orientation.orientation_degrees == 180
    assert 0 < orientation.orientation_confidence < 10
    assert orientation.review
    proposed = propose([path], [result], profile())
    assert proposed.layout is None
    assert any(o.reason == "uncertain_orientation" for o in proposed.review)
    assert not any(o.operation == "rotate" for o in proposed.actions)


def test_no_text_skew_review(tmp_path):
    path = tmp_path / "blank.pdf"
    with pikepdf.Pdf.new() as pdf:
        pdf.add_blank_page()
        pdf.save(path)
    result = recognition.recognize_pdf(path, profile(orientation=False))
    assert find(result, "skew").skew_degrees is None
    assert find(result, "skew").review == ("No text lines for skew measurement",)
    result = recognition.recognize_pdf(path, profile())
    assert find(result, "orientation").orientation_degrees is None
    assert find(result, "orientation").review
    assert find(result, "skew").review


def test_beyond_skew_limit_reviewed(tmp_path):
    native, _ = sheet()
    path = tmp_path / "skew.pdf"
    path.write_bytes(simulate(native, [Distortion(skew_degrees=2)]))
    result = recognition.recognize_pdf(path, profile(max_skew_degrees=1))
    assert find(result, "skew").skew_degrees > 1
    assert find(result, "skew").review == ("Skew exceeds maximum degrees",)


def test_upside_down_ocr_corner_order_and_cache(tmp_path, scan, monkeypatch):
    path = tmp_path / "turned.pdf"
    path.write_bytes(rotated(scan, 180))
    store = tmp_path / "store"
    policy = profile(ocr=True)
    result = recognition.recognize_pdf(path, policy, store=store)
    assert find(result, "text_source").text_source.orientation_applied == 180
    lines = [o for o in result.observations if o.kind == "ocr_text"]
    assert len(lines) == 8 and any("2026" in o.value for o in lines)
    for line in lines:
        tl, tr, br, bl = [point_to_pixel(line.raster, *p) for p in line.location]
        assert tl[0] > tr[0] and tl[1] > bl[1]
        assert tr[1] == pytest.approx(tl[1])
        assert br[0] == pytest.approx(tr[0])
    _check_shape(result, policy)
    run = recognition.run_worker
    calls = []

    def track(request, **kwargs):
        calls.append(request.operation)
        return run(request, **kwargs)

    monkeypatch.setattr(recognition, "run_worker", track)
    assert recognition.recognize_pdf(path, policy, store=store) == result
    assert "recognize" not in calls
    # Plant a schema-valid cache shape with orientation silently removed: recompute it.
    cached = result.model_copy(
        update={"observations": tuple(o for o in result.observations if o.kind != "orientation")}
    )
    monkeypatch.setattr(recognition, "load_page", lambda *args: cached)
    assert recognition.recognize_pdf(path, policy, store=store) == result
    assert "recognize" in calls
    # Same profile binding is not enough: unexpected kinds/shapes cannot be adopted.
    for geometry in (None, GeometryRules(orientation=False), GeometryRules(skew=False)):
        disabled = RecognitionProfile(
            name=policy.name, revision=1, ocr=policy.ocr, geometry=geometry
        )
        with pytest.raises(IsolationError, match="WORKER_PROTOCOL"):
            _check_shape(result, disabled)
    for kind in ("orientation", "skew"):
        missing = result.model_copy(
            update={"observations": tuple(o for o in result.observations if o.kind != kind)}
        )
        with pytest.raises(IsolationError, match="WORKER_PROTOCOL"):
            _check_shape(missing, policy)
    # An unknown/low-confidence turn must not be claimed as applied by a forged cache entry.
    item = find(result, "orientation")
    forged = item.model_copy(update={"orientation_confidence": 0.1})
    with pytest.raises(IsolationError, match="WORKER_PROTOCOL"):
        _check_shape(
            result.model_copy(
                update={
                    "observations": tuple(forged if o is item else o for o in result.observations)
                }
            ),
            policy,
        )


@pytest.mark.parametrize("code", ["WORKER_TIMEOUT", "RESOURCE_LIMIT"])
def test_geometry_timeout_is_explicit_and_not_cached(tmp_path, scan, monkeypatch, code):
    path = tmp_path / "scan.pdf"
    path.write_bytes(scan)
    run = recognition.run_worker
    calls = []

    def fail(request, **kwargs):
        if request.operation == "recognize":
            calls.append(request.pages)
            raise IsolationError(code)
        return run(request, **kwargs)

    monkeypatch.setattr(recognition, "run_worker", fail)
    policy = profile(ocr=True)
    for _ in range(2):
        result = recognition.recognize_pdf(path, policy, store=tmp_path / "store")
        assert find(result, "orientation").orientation_degrees is None
        assert find(result, "orientation").review == (code,)
        assert find(result, "skew").skew_degrees is None
        assert find(result, "text_source").text_source.status == "incomplete"
        _check_shape(result, policy)
    assert calls == [(1,), (1,)]


def test_cache_key_binds_osd_model():
    from iceshelf_capture.models_observation import Engine
    from iceshelf_capture.recognition_cache import artifact_key

    policy = profile(ocr=True)
    a = Engine(name="tesseract", version="5", parameters={"osd": "a" * 64})
    b = Engine(name="tesseract", version="5", parameters={"osd": "b" * 64})
    renderer = Engine(name="pdfium", version="156")
    assert artifact_key("c" * 64, 1, policy, a, renderer) != artifact_key(
        "c" * 64, 1, policy, b, renderer
    )


@pytest.mark.parametrize("bad", [-1, float("nan"), float("inf")])
def test_geometry_threshold_strict(bad):
    with pytest.raises(ValidationError):
        GeometryRules(min_orientation_confidence=bad)
