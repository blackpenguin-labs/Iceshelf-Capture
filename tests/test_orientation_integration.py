"""Upright OCR placement and per-job native handle lifetime, with real synthetic scans."""

import io

import pikepdf
import pytest

from corpus.eval_orientation import rotated, sheet
from corpus.eval_textlayer import evaluate
from corpus.orientation_pages import pages
from corpus.scansim import Distortion, simulate
from iceshelf_capture.geometry import RasterGeometry, point_to_pixel
from iceshelf_capture.models_observation import Engine, ProfileRef
from iceshelf_capture.models_recognition import (
    GeometryRules,
    OCRRules,
    OrientationComparisonRules,
    RecognitionProfile,
)
from iceshelf_capture.native_ocr import line_observations
from iceshelf_capture.native_tesseract import Line
from iceshelf_capture.proposals import propose
from iceshelf_capture.recognition import recognize_pdf
from iceshelf_capture.recognition_context import PageContext

pytestmark = pytest.mark.tessdata


def test_upside_down_textlayer_placement():
    result = evaluate()
    assert result["ok"]
    assert result["scenarios"]["upside-down"]["decision"] == "add"
    assert result["upside_down_extracted_quality"]["cer"] <= 0.02
    assert result["upside_down_extracted_quality"]["word_recall"] >= 0.95
    assert result["pixel_identical_150_dpi"]
    assert result["max_placement_error_pt"] < 2
    assert len(result["content_quarter_turns"]) == 2
    for row in result["content_quarter_turns"]:
        assert row["ok"]
        assert row["orientation_applied"] in (90, 270)
        assert row["placement_error_pt"] < 2
        assert row["cer"] <= 0.02 and row["word_recall"] >= 0.95


@pytest.mark.parametrize(
    "turn, expected",
    [
        (0, [(5, 10), (100, 10), (100, 30), (5, 30)]),
        (90, [(10, 295), (10, 200), (30, 200), (30, 295)]),
        (180, [(195, 290), (100, 290), (100, 270), (195, 270)]),
        (270, [(190, 5), (190, 100), (170, 100), (170, 5)]),
    ],
)
def test_reading_corner_order_after_raster_turn(turn, expected):
    class Stub:
        engine = Engine(name="test", version="1")

        def read(self, *args, **kwargs):
            return [Line("text", (5, 10, 100, 30), 0.9)], ()

    geometry = RasterGeometry(
        media_box=(10, 20, 210, 320),
        crop_box=(10, 20, 210, 320),
        rotation_clockwise=0,
        dpi=72,
        width_px=200,
        height_px=300,
    )
    policy = RecognitionProfile(name="test", revision=1, ocr=OCRRules(languages=("deu",)))
    context = PageContext(
        page_number=1,
        page_id="page",
        source_sha256="a" * 64,
        profile=policy,
        profile_ref=ProfileRef(name="test", revision=1),
    )
    lines, _ = line_observations(Stub(), None, geometry, context, orientation=turn)
    actual = [point_to_pixel(geometry, *p) for p in lines[0].location]
    assert actual == expected


def test_osd_and_ocr_handles_reused_per_job(tmp_path, monkeypatch):
    from iceshelf_capture import native_tesseract
    from iceshelf_capture.native_recognition import recognize
    from iceshelf_capture.worker_protocol import WorkerRequest

    native, _ = sheet()
    path = tmp_path / "scan.pdf"
    with pikepdf.open(io.BytesIO(simulate(native, [Distortion()]))) as pdf:
        pdf.pages.append(pdf.pages[0])
        pdf.save(path)
    policy = RecognitionProfile(
        name="handles",
        revision=1,
        dpi=300,
        ocr=OCRRules(languages=("deu",)),
        geometry=GeometryRules(),
    )
    original = native_tesseract.Tesseract
    instances = []

    def track(*args, **kwargs):
        engine = original(*args, **kwargs)
        instances.append(engine)
        return engine

    monkeypatch.setattr(native_tesseract, "Tesseract", track)
    result = recognize(
        WorkerRequest(operation="recognize", input_path=str(path), profile=policy, pages=(1, 2))
    )
    assert len(instances) == 2  # OCR/layout + independent OSD model
    assert all(engine.handle is None for engine in instances)
    assert {o.kind for o in result.observations} == {
        "orientation",
        "skew",
        "text_source",
        "ocr_text",
    }


def test_an_upside_down_receipt_with_an_uncertain_osd_result_is_turned(tmp_path):
    path = tmp_path / "receipt.pdf"
    path.write_bytes(rotated(simulate(pages(["receipt"]), [Distortion()]), 180))
    policy = RecognitionProfile(
        name="receipt",
        revision=1,
        dpi=200,
        ocr=OCRRules(languages=("deu",)),
        geometry=GeometryRules(ocr_comparison=OrientationComparisonRules()),
    )
    result = recognize_pdf(path, policy)
    item = next(o for o in result.observations if o.kind == "orientation")
    assert item.orientation_confidence < policy.geometry.min_orientation_confidence
    proposal = propose([path], [result], policy)
    assert proposal.layout.outputs[0].pages == ("1:1@180",)
    assert not proposal.review
