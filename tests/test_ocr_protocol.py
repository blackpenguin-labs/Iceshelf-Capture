"""Parent verification, CLI summary, metric negative controls, and geometry contracts."""

import json
import subprocess
import sys

import pytest
from typer.testing import CliRunner

from corpus.eval_ocr import metrics
from iceshelf_capture.cli import app
from iceshelf_capture.errors import IsolationError
from iceshelf_capture.geometry import RasterGeometry, point_to_pixel
from iceshelf_capture.models_observation import (
    Engine,
    Observation,
    ObservationSet,
    ProfileRef,
    TextSource,
)
from iceshelf_capture.recognition import _check, _check_ocr

pytestmark = pytest.mark.tessdata


def test_metric_negative_controls():
    assert metrics("one two three", "one two three") == {"cer": 0, "word_recall": 1}
    assert metrics("one two three", "three two one")["cer"] > 0.5
    assert metrics("one two three", "one")["word_recall"] < 0.5


def test_cli_summary_and_reuse(source, tmp_path):
    profile = tmp_path / "profile.json"
    profile.write_text(
        json.dumps(
            {"name": "cli-ocr", "revision": 1, "ocr": {"languages": ["deu"], "pages": "all"}}
        )
    )
    result = CliRunner().invoke(
        app,
        [
            "recognize",
            str(source),
            "--profile",
            str(profile),
            "--output",
            str(tmp_path / "observations.json"),
            "--store",
            str(tmp_path / "store"),
        ],
    )
    assert result.exit_code == 0, result.output
    summary = json.loads(result.stdout)
    assert summary["complete"] == 3
    assert summary["incomplete"] == 0
    assert summary["observations"]["ocr_text"] >= 3
    assert "review_needed" in summary
    assert source.is_file()


def test_parent_import_does_not_load_native():
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            "import iceshelf_capture.cli; import sys; "
            "assert not any(m in sys.modules for m in "
            "('pikepdf', 'pypdfium2', 'iceshelf_capture.native_tesseract'))",
        ],
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr


def test_cache_key_binds_language_data():
    from iceshelf_capture.models_recognition import OCRRules, RecognitionProfile
    from iceshelf_capture.recognition_cache import artifact_key

    profile = RecognitionProfile(name="key", revision=1, ocr=OCRRules(languages=("deu",)))
    engine = Engine(name="tesseract", version="5", parameters={"deu": "a" * 64})
    renderer = Engine(name="pdfium", version="156")
    original = artifact_key("b" * 64, 1, profile, engine, renderer)
    changed = engine.model_copy(update={"parameters": {"deu": "c" * 64}})
    assert artifact_key("b" * 64, 1, profile, changed, renderer) != original
    assert artifact_key("b" * 64, 2, profile, engine, renderer) != original
    assert artifact_key("c" * 64, 1, profile, engine, renderer) != original
    assert (
        artifact_key("b" * 64, 1, profile, engine.model_copy(update={"version": "6"}), renderer)
        != original
    )


def test_parent_binding_and_missing_source_rejected():
    engine = Engine(name="tesseract", version="5", parameters={"languages": "deu"})
    ref = ProfileRef(name="test", revision=1)
    digest = "a" * 64
    source = Observation(
        kind="text_source",
        source_page_id=f"sha256:{digest}:page:1",
        source_sha256=digest,
        profile=ref,
        engine=engine,
        text_source=TextSource(
            page_class="native",
            character_count=1,
            image_coverage=0,
            decision="text_layer",
            status="not_required",
        ),
    )
    result = ObservationSet(
        operation="recognize",
        source_sha256=digest,
        profile=ref,
        profile_sha256="b" * 64,
        pages=(1,),
        observations=(source,),
    )
    _check(result, digest, (1,), ref, "b" * 64)
    _check_ocr(result, engine)
    with pytest.raises(IsolationError):
        _check(result, "c" * 64, (1,), ref, "b" * 64)
    with pytest.raises(IsolationError):
        _check_ocr(result.model_copy(update={"observations": ()}), engine)
    with pytest.raises(IsolationError):
        _check_ocr(result.model_copy(update={"observations": (source, source)}), engine)


@pytest.mark.parametrize("turn", [0, 90, 180, 270])
def test_line_polygon_uses_raster_geometry(turn):
    from iceshelf_capture.geometry import expected_size
    from iceshelf_capture.models_recognition import OCRRules, RecognitionProfile
    from iceshelf_capture.native_ocr import line_observations
    from iceshelf_capture.native_tesseract import Line
    from iceshelf_capture.recognition_context import PageContext

    width, height = expected_size((20, 30, 580, 800), turn, 200)
    geometry = RasterGeometry(
        media_box=(10, 10, 600, 850),
        crop_box=(20, 30, 580, 800),
        rotation_clockwise=turn,
        dpi=200,
        width_px=width,
        height_px=height,
    )
    profile = RecognitionProfile(name="geometry", revision=1, ocr=OCRRules(languages=("deu",)))
    context = PageContext(
        page_number=1,
        page_id="page",
        source_sha256="a" * 64,
        profile=profile,
        profile_ref=ProfileRef(name=profile.name, revision=1),
    )

    class EngineStub:
        engine = Engine(name="test", version="1")

        def read(self, *args, **kwargs):
            return [Line("text", (5, 10, 100, 30), 0.5)], ()

    found, _ = line_observations(EngineStub(), None, geometry, context, offset=(20, 40))
    pixels = [point_to_pixel(geometry, *point) for point in found[0].location]
    for actual, expected in zip(pixels, [(25, 50), (120, 50), (120, 70), (25, 70)], strict=True):
        assert actual == pytest.approx(expected)
    assert found[0].review
