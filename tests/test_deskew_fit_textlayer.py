"""Text-layer quads on a fitted page follow the written scaled matrix (#71)."""

import json
import math

import pytest
from test_deskew_fit import DEGREES, edge_scan
from test_deskew_textlayer import independent

from iceshelf_capture.batch_compose import create_batch_plan
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.deskew import deskew_matrix, map_page_polygon
from iceshelf_capture.models_batch import LayoutOutputV2, LayoutV2
from iceshelf_capture.models_recognition import OCRRules, RecognitionProfile
from iceshelf_capture.recognition import recognize_pdf
from iceshelf_capture.status import run_status
from iceshelf_capture.textlayer_execution import apply_textlayer_plan
from iceshelf_capture.textlayer_planning import create_textlayer_plan

pytestmark = pytest.mark.tessdata


@pytest.fixture(scope="module", params=[(0.4, DEGREES, "plan/5"), (2.2, 2.2, "plan/6")])
def fitted_layer_run(tmp_path_factory, request):
    skew, degrees, schema = request.param
    root = tmp_path_factory.mktemp("fit-textlayer")
    source = root / "scan.pdf"
    source.write_bytes(edge_scan(skew=skew))
    profile = RecognitionProfile(
        name="deskew-layer", revision=1, dpi=200, ocr=OCRRules(languages=("deu",))
    )
    observation = root / "observations.json"
    observation.write_text(recognize_pdf(source, profile).model_dump_json())
    plan = create_batch_plan(
        [source],
        LayoutV2(
            schema_version="layout/2",
            outputs=(LayoutOutputV2(pages=(f"1:1~{degrees}",)),),
        ),
    )
    assert plan.schema_version == schema
    run = root / "run"
    run_manifest = apply_batch_plan(plan, [source], run)
    layer = create_textlayer_plan(run, [observation], profiles=(profile,))
    target = root / "searchable"
    manifest = apply_textlayer_plan(layer, run, [observation], target)
    return run, run_manifest, observation, layer, target, manifest


def test_quads_are_mapped_through_the_scaled_matrix(fitted_layer_run, tmp_path):
    run, run_manifest, observation, layer, target, manifest = fitted_layer_run
    record = run_manifest.outputs[0].pages[0].deskew
    assert record.scale < 1.0
    assert layer.schema_version == "textlayer-plan/4" and run_status(target).state == "complete"
    page = layer.outputs[0].pages[0]
    assert page.decision == "add" and page.reason == "ocr"
    # The text-layer page keeps the textlayer-plan/4 record shape; its matrix is the written
    # (scaled) one, so the quads move exactly like the ink.
    assert page.deskew.matrix == record.matrix and not hasattr(page.deskew, "scale")
    ocr = next(
        o for o in json.loads(observation.read_text())["observations"] if o["kind"] == "ocr_text"
    )
    original = tuple(tuple(point) for point in ocr["location"])
    first = page.lines[0].polygon
    mapped = map_page_polygon(record.matrix, page.media_box, original)
    assert [v for point in first for v in point] == pytest.approx(
        [v for point in mapped for v in point]
    )
    # A pure rotation would have placed the quad elsewhere: the scale is visible in it.
    pure = deskew_matrix(record.degrees, (0.0, 0.0, page.media_box[2], page.media_box[3]))
    unscaled = map_page_polygon(pure, page.media_box, original)
    assert max(math.dist(a, b) for a, b in zip(first, unscaled, strict=True)) > 0.3
    plan_file = tmp_path / "layer.json"
    plan_file.write_text(layer.model_dump_json())
    rows = independent(run / "result-1.pdf", target / "searchable-1.pdf", plan_file)
    assert 0 < rows[0]["placement_error_pt"] <= 2.0 and rows[0]["pixel_identical"]
    assert manifest.outputs[0].output.pages[0].deskew == page.deskew
