"""Zone OCR follows the confident upright turn, without moving source polygons."""

import pytest

from corpus.eval_zones import FORM_SHEET, PROFILE_PATH, _single_page, _zone_errors, _zones
from corpus.scansim import Distortion, simulate
from corpus.testpack import build
from iceshelf_capture.models_recognition import GeometryRules, OCRRules, load_profile
from iceshelf_capture.recognition import recognize_pdf

pytestmark = pytest.mark.tessdata


def test_pre_review_geometry_cache_is_invalidated():
    from iceshelf_capture.models_observation import Engine
    from iceshelf_capture.models_recognition import profile_digest
    from iceshelf_capture.publication import canonical_json, sha256
    from iceshelf_capture.recognition_cache import artifact_key

    policy = load_profile(PROFILE_PATH)
    engine = Engine(name="tesseract", version="test")
    renderer = Engine(name="pdfium", version="156")
    legacy = sha256(
        canonical_json(
            {
                "profile": profile_digest(policy),
                "engine": engine.model_dump(mode="json"),
                "renderer": renderer.model_dump(mode="json"),
                "implementation": "ocr-geometry/2",
            }
        )
    )
    assert artifact_key("a" * 64, 1, policy, engine, renderer).params_digest != legacy


def test_upside_down_form_zone_values(tmp_path):
    data, labels = build()
    distortion = Distortion(upside_down=True, skew_degrees=-2.0)
    path = tmp_path / "form.pdf"
    path.write_bytes(simulate(_single_page(data, FORM_SHEET), [distortion]))
    base = load_profile(PROFILE_PATH)
    # Keep OCR zones inside the printed field borders.
    zones = base.zones.model_copy(
        update={
            "zones": tuple(
                z.model_copy(
                    update={
                        "source": "ocr",
                        "box": (z.box[0] + 4.0, z.box[1] + 4.0, z.box[2] - 4.0, z.box[3] - 4.0),
                    }
                )
                for z in base.zones.zones
            )
        }
    )
    policy = base.model_copy(
        update={
            "dpi": 300.0,
            "zones": zones,
            "ocr": OCRRules(languages=("deu",)),
            "geometry": GeometryRules(),
        }
    )
    result = recognize_pdf(path, policy)
    source = next(o for o in result.observations if o.kind == "text_source")
    assert source.text_source.orientation_applied == 180
    found = _zones(result)
    for truth in labels.sheets[FORM_SHEET - 1].zones:
        assert found[truth.name].value == truth.value
        box = next(z.box for z in zones.zones if z.name == truth.name)
        assert _zone_errors(found[truth.name], box, distortion) < 3.0
