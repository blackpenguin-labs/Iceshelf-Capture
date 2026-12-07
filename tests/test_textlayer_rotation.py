"""An already-rotated, cropped page uses the OCR quad's displayed reading direction."""

import json

import pikepdf
import pytest
from test_textlayer import independent

from iceshelf_capture.batch_compose import create_batch_plan
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.geometry import RasterGeometry, quad_to_points
from iceshelf_capture.models_batch import Layout, LayoutOutput
from iceshelf_capture.models_observation import (
    Engine,
    Observation,
    ObservationSet,
    ProfileRef,
    TextSource,
)
from iceshelf_capture.models_recognition import OCRRules, RecognitionProfile, profile_digest
from iceshelf_capture.pdf_io import inspect_pdf
from iceshelf_capture.publication import sha256
from iceshelf_capture.textlayer_execution import apply_textlayer_plan
from iceshelf_capture.textlayer_planning import create_textlayer_plan

pytestmark = pytest.mark.tessdata


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_pre_rotated_crop_origin_and_direction(tmp_path, rotation):
    source = tmp_path / "source.pdf"
    with pikepdf.Pdf.new() as pdf:
        page = pdf.add_blank_page(page_size=(300, 400))
        page.mediabox = [10, 20, 310, 420]
        page.cropbox = [30, 50, 290, 390]
        page.rotate(rotation, relative=False)
        pdf.save(source)
    inventory = inspect_pdf(source)
    digest = sha256(source.read_bytes())
    raster = RasterGeometry(
        media_box=(10, 20, 310, 420),
        crop_box=(30, 50, 290, 390),
        rotation_clockwise=rotation,
        dpi=72,
        width_px=340 if rotation in (90, 270) else 260,
        height_px=260 if rotation in (90, 270) else 340,
    )
    profile = RecognitionProfile(name="synthetic", revision=1, ocr=OCRRules(languages=("deu",)))
    common = dict(
        source_page_id=inventory.pages[0].page_id,
        source_sha256=digest,
        engine=Engine(name="synthetic-ocr", version="1"),
        profile=ProfileRef(name="synthetic", revision=1),
        raster=raster,
    )
    observations = ObservationSet(
        operation="recognize",
        source_sha256=digest,
        profile=common["profile"],
        profile_sha256=profile_digest(profile),
        pages=(1,),
        observations=(
            Observation(
                kind="text_source",
                text_source=TextSource(
                    page_class="empty",
                    character_count=0,
                    image_coverage=0,
                    decision="ocr",
                    status="complete",
                ),
                **common,
            ),
            Observation(
                kind="ocr_text",
                value="Rotated reading direction",
                confidence=1.0,
                location=quad_to_points(raster, ((30, 40), (220, 40), (220, 60), (30, 60))),
                **common,
            ),
        ),
    )
    observed = tmp_path / "observed.json"
    observed.write_text(observations.model_dump_json())
    run = tmp_path / "run"
    apply_batch_plan(
        create_batch_plan(
            [source],
            Layout(
                schema_version="layout/1",
                outputs=(LayoutOutput(pages=("1:1",)),),
            ),
        ),
        [source],
        run,
    )
    plan = create_textlayer_plan(run, [observed], profiles=(profile,))
    target = tmp_path / "searchable"
    apply_textlayer_plan(plan, run, [observed], target)
    reader = independent(run / "result-1.pdf", target / "searchable-1.pdf")[0]
    assert reader["identical"]
    assert "Rotated reading direction" in reader["text"]
    with pikepdf.open(target / "searchable-1.pdf") as pdf:
        operators = pikepdf.parse_content_stream(pdf.pages[0].obj.Contents[-1])
        matrix = next([float(v) for v in args] for args, op in operators if str(op) == "Tm")
    assert matrix[:4] == pytest.approx(
        {
            0: [1, 0, 0, 1],
            90: [0, 1, -1, 0],
            180: [-1, 0, 0, -1],
            270: [0, -1, 1, 0],
        }[rotation]
    )
    assert (
        json.loads((target / "manifest.json").read_text())["outputs"][0]["output"]["pages"][0][
            "line_count"
        ]
        == 1
    )
