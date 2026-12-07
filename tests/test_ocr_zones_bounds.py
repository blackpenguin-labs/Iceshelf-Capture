"""Registered OCR regions and bounded line output, using only synthetic pages."""

import io
import math
from pathlib import Path
from types import SimpleNamespace

import pikepdf
import pytest
from pydantic import ValidationError

from corpus.scansim import Distortion, simulate
from corpus.testpack import build
from iceshelf_capture.models_observation import (
    Engine,
    Observation,
    ObservationSet,
    ProfileRef,
    TextSource,
)
from iceshelf_capture.models_recognition import (
    AnchorSpec,
    OCRRules,
    RecognitionProfile,
    ZoneSpec,
    ZoneTemplate,
    load_profile,
    profile_digest,
)
from iceshelf_capture.recognition import recognize_pdf

pytestmark = pytest.mark.tessdata


def test_registered_ocr_zones(tmp_path):
    profile = load_profile(Path("corpus/profiles/testpack-form.json"))
    zones = profile.zones.model_copy(
        update={"zones": tuple(z.model_copy(update={"source": "ocr"}) for z in profile.zones.zones)}
    )
    profile = profile.model_copy(update={"zones": zones, "ocr": OCRRules(languages=("deu",))})
    data, labels = build()
    with pikepdf.open(io.BytesIO(data)) as pdf:
        for i in reversed(range(len(pdf.pages))):
            if i != 3:
                del pdf.pages[i]
        output = io.BytesIO()
        pdf.save(output)
    path = tmp_path / "form.pdf"
    path.write_bytes(simulate(output.getvalue(), [Distortion()]))
    result = recognize_pdf(path, profile)
    found = [o for o in result.observations if o.kind == "zone_text"]
    assert len(found) == len(labels.sheets[3].zones)
    for observation, truth in zip(found, labels.sheets[3].zones, strict=True):
        assert observation.value == truth.value
        assert observation.engine.name == "tesseract"
        assert observation.engine.parameters["zone"] == truth.name
        assert observation.location and observation.raster
    # Negative control: text-layer zones still do not silently OCR a raster.
    unchanged = recognize_pdf(path, load_profile(Path("corpus/profiles/testpack-form.json")))
    assert all(o.value is None for o in unchanged.observations if o.kind == "zone_text")


def test_one_tesseract_per_job(tmp_path, monkeypatch):
    from iceshelf_capture import native_recognition, native_tesseract
    from iceshelf_capture.worker_protocol import WorkerRequest

    profile = load_profile(Path("corpus/profiles/testpack-form.json"))
    payload = profile.model_dump()
    payload["ocr"] = {"languages": ("deu",)}
    for zone in payload["zones"]["zones"]:
        zone["source"] = "ocr"
    profile = type(profile).model_validate(payload)
    path = tmp_path / "pack.pdf"
    path.write_bytes(build()[0])
    real = native_tesseract.Tesseract
    created = []

    def create(languages):
        instance = real(languages)
        created.append(instance)
        return instance

    monkeypatch.setattr(native_tesseract, "Tesseract", create)
    result = native_recognition.recognize(
        WorkerRequest(operation="recognize", input_path=str(path), pages=(4,), profile=profile)
    )
    zones = [o for o in result.observations if o.kind == "zone_text"]
    assert len(zones) == len(profile.zones.zones) > 1
    assert len(created) == 1
    assert created[0].handle is None  # closed once the job ends
    assert {o.engine.parameters["zone"] for o in zones} == {z.name for z in profile.zones.zones}


def test_ocr_zone_requires_rules():
    profile = load_profile(Path("corpus/profiles/testpack-form.json"))
    data = profile.model_dump()
    data["zones"]["zones"][0]["source"] = "ocr"
    with pytest.raises(ValidationError, match="OCR zones require"):
        type(profile).model_validate(data)


def test_strict_text_source_fields():
    with pytest.raises(ValidationError):
        TextSource(
            page_class="native",
            character_count=None,
            image_coverage=0,
            decision="text_layer",
            status="complete",
        )
    with pytest.raises(ValidationError):
        Observation(
            kind="text_source",
            source_page_id="page",
            source_sha256="a" * 64,
            engine={"name": "test", "version": "1"},
        )


@pytest.mark.parametrize("limit", ["MAX_LINES", "MAX_LINE_TEXT", "MAX_PAGE_TEXT"])
def test_overflow_is_visible(tmp_path, monkeypatch, limit):
    # Exercise the real C iterator directly with a tiny bound, not a mocked success.
    from PIL import Image, ImageDraw, ImageFont

    from iceshelf_capture import native_tesseract as native

    image = Image.new("L", (1200, 300), 255)
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=40)
    draw.text((30, 30), "Rechnung 2026 Nummer 0042", fill=0, font=font)
    draw.text((30, 120), "Betrag 1234 Euro", fill=0, font=font)
    engine = native.Tesseract(("deu",))
    try:
        lines, reasons = engine.read(image, 200, zone=True)
        assert lines and not reasons
        monkeypatch.setattr(native, limit, 0)
        lines, reasons = engine.read(image, 200, zone=True)
        assert reasons == (native.OVERFLOW,)
        assert not lines
    finally:
        engine.close()


@pytest.mark.parametrize("orientation", [0, 90, 180, 270])
@pytest.mark.parametrize(
    "polygon",
    [
        ((20, 15), (90, 30), (85, 60), (15, 45)),  # skewed
        ((20, 15), (90, 15), (90, 60), (20, 60)),  # axis aligned
        ((-10, -5), (140, 20), (130, 90), (-20, 65)),  # clipped on every edge
    ],
)
def test_zone_masks_every_turn_without_changing_source(orientation, polygon):
    from PIL import Image, ImageDraw

    from iceshelf_capture.geometry import RasterGeometry
    from iceshelf_capture.native_geometry import turn_upright
    from iceshelf_capture.native_ocr import read_zone

    width, height = 120, 80
    image = Image.new("L", (width, height), 0)
    before = image.tobytes()
    upright = turn_upright(image, orientation)
    geometry = RasterGeometry(
        media_box=(0, 0, width, height),
        crop_box=(0, 0, width, height),
        rotation_clockwise=0,
        dpi=72,
        width_px=width,
        height_px=height,
    )
    profile = RecognitionProfile(name="mask", revision=1, ocr=OCRRules(languages=("eng",)))
    context = SimpleNamespace(
        profile=profile,
        profile_ref=ProfileRef(name=profile.name, revision=1),
        page_id="page",
        source_sha256="a" * 64,
    )

    def forward(point):
        x, y = point
        return {
            0: (x, y),
            90: (height - y, x),
            180: (width - x, height - y),
            270: (y, width - x),
        }[orientation]

    pixels = [forward(p) for p in polygon]
    left = max(0, math.floor(min(x for x, _ in pixels)))
    top = max(0, math.floor(min(y for _, y in pixels)))
    right = min(upright.width, math.ceil(max(x for x, _ in pixels)))
    bottom = min(upright.height, math.ceil(max(y for _, y in pixels)))
    expected = Image.new("L", (right - left, bottom - top), 255)
    ImageDraw.Draw(expected).polygon([(x - left, y - top) for x, y in pixels], fill=0)
    assert expected.getextrema()[0] == 0  # Inside ink survives.
    if polygon[0][1] != polygon[1][1]:
        assert expected.getextrema()[1] == 255  # Outside ink must be masked.

    class InspectPixels:
        engine = Engine(name="test", version="1")

        def read(self, crop, dpi, *, zone):
            assert zone and dpi == 72
            assert crop.size == expected.size
            assert crop.tobytes() == expected.tobytes()
            return [], ()

    result = read_zone(
        upright, geometry, context, polygon, "field", InspectPixels(), orientation=orientation
    )
    assert result.location == polygon
    assert result.value == ""
    assert not result.review
    assert image.tobytes() == before
    assert upright.getextrema() == (0, 0)


def _skewed_zone_page(tmp_path, *, inside):
    from PIL import Image, ImageDraw, ImageFont

    from iceshelf_capture.registration import Similarity

    angle = math.radians(8)
    fit = Similarity(
        1,
        8,
        600 - 600 * math.cos(angle) + 400 * math.sin(angle),
        400 - 600 * math.sin(angle) - 400 * math.cos(angle),
    )
    image = Image.new("L", (1200, 800), 255)
    draw = ImageDraw.Draw(image)
    anchors = ((100, 100), (900, 100), (100, 500))
    for x, y in anchors:
        draw.polygon(fit.map_box((x - 10, y - 10, x + 10, y + 10)), fill=0)
    font = ImageFont.load_default(size=32)
    draw.text((650, 270), "OUTSIDE", fill=0, font=font)
    zone = (300, 300, 900, 400)
    mask = Image.new("L", image.size, 0)
    ImageDraw.Draw(mask).polygon(fit.map_box(zone), fill=255)
    assert not any(
        p < 128 and m
        for p, m in zip(image.get_flattened_data(), mask.get_flattened_data(), strict=True)
    )
    if inside:
        draw.text((500, 340), "INSIDE", fill=0, font=font)
        # The positive control's complete glyphs, not just their centers, are inside.
        ink = Image.new("L", image.size, 0)
        ImageDraw.Draw(ink).text((500, 340), "INSIDE", fill=255, font=font)
        assert not any(
            p and not m
            for p, m in zip(ink.get_flattened_data(), mask.get_flattened_data(), strict=True)
        )
    profile = RecognitionProfile(
        name="skewed-zone",
        revision=1,
        dpi=72,
        ocr=OCRRules(languages=("eng",)),
        zones=ZoneTemplate(
            page_size=(1200, 800),
            anchors=tuple(
                AnchorSpec(name=f"a{i}", kind="mark", position=pos, mark_size=20, search_radius=144)
                for i, pos in enumerate(anchors)
            ),
            zones=(ZoneSpec(name="field", box=zone, source="ocr"),),
        ),
    )
    path = tmp_path / "synthetic.pdf"
    image.save(path, "PDF", resolution=72)
    return path, profile


@pytest.mark.parametrize("inside", [False, True])
def test_skewed_upright_zone_excludes_neighboring_text(tmp_path, inside):
    path, profile = _skewed_zone_page(tmp_path, inside=inside)
    before = path.read_bytes()
    result = recognize_pdf(path, profile)  # the suite's isolation_mode fixture selects the mode
    registration = next(o for o in result.observations if o.kind == "registration")
    assert registration.value == "matched"
    assert registration.engine.parameters["turn"] == "0"
    assert registration.skew_degrees == pytest.approx(8, abs=0.2)
    source = next(o for o in result.observations if o.kind == "text_source")
    assert source.text_source.orientation_applied == 0
    zone = next(o for o in result.observations if o.kind == "zone_text")
    assert zone.value == ("INSIDE" if inside else "")
    assert not zone.review
    assert path.read_bytes() == before


def test_pre_mask_revision_cache_entry_is_not_reused(tmp_path):
    from iceshelf_capture.artifact_store import ArtifactStore
    from iceshelf_capture.journal import writer_lock
    from iceshelf_capture.publication import canonical_json, sha256
    from iceshelf_capture.recognition_cache import artifact_key, load_page

    profile = RecognitionProfile(name="mask", revision=1, ocr=OCRRules(languages=("eng",)))
    engine = Engine(name="tesseract", version="test")
    renderer = Engine(name="pdfium", version="156")
    current = artifact_key("a" * 64, 1, profile, engine, renderer)
    legacy = current.model_copy(
        update={
            "params_digest": sha256(
                canonical_json(
                    {
                        "profile": profile_digest(profile),
                        "engine": engine.model_dump(mode="json"),
                        "renderer": renderer.model_dump(mode="json"),
                        "implementation": "ocr-geometry/3",
                    }
                )
            )
        }
    )
    result = ObservationSet(
        operation="recognize",
        source_sha256="a" * 64,
        profile=ProfileRef(name=profile.name, revision=1),
        profile_sha256=profile_digest(profile),
        pages=(1,),
        observations=(
            Observation(
                kind="text_source",
                source_page_id="sha256:" + "a" * 64 + ":page:1",
                source_sha256="a" * 64,
                engine=engine,
                text_source=TextSource(
                    page_class="scanned",
                    character_count=0,
                    image_coverage=1,
                    decision="ocr",
                    status="complete",
                ),
            ),
        ),
    )
    store = ArtifactStore(tmp_path)
    with writer_lock(tmp_path):
        blob = store.put(result.model_dump_json().encode())
        store.append(legacy, blob)
    assert load_page(store, legacy) == result  # A valid old entry really exists.
    assert load_page(store, current) is None
