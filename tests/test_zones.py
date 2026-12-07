"""Zones and anchor registration (#9), end to end through ``recognize_pdf``.

Covers the acceptance criteria of issue #9: digital form values, simulated scans
(shifted, skewed, upside down), a page with /Rotate 90 and an offset CropBox, and wrong
templates rejected without any zone value.
"""

import io
import json
import math
from pathlib import Path

import pikepdf
import pypdfium2 as pdfium
import pytest
from pydantic import ValidationError

from corpus.scansim import Distortion, simulate
from corpus.testpack import PAGE_H, PAGE_W, PackLabels, build
from iceshelf_capture.models_observation import ObservationSet
from iceshelf_capture.models_recognition import RecognitionProfile, load_profile
from iceshelf_capture.recognition import recognize_pdf

PROFILE_PATH = Path(__file__).resolve().parents[1] / "corpus" / "profiles" / "testpack-form.json"
FORM = 4  # 1 separator, 2 codes-matrix, 3 codes-linear, 4 form, 5 text, 6 margin
TEXT_SHEET = 5
ZONE_TOLERANCE_PT = 3.0
HARSH = Distortion(
    skew_degrees=3.0,
    shift=(6.0, -4.0),
    blur_radius=0.8,
    noise_amplitude=24.0,
    contrast=0.85,
    jpeg_quality=70,
)


@pytest.fixture(scope="module")
def pack() -> tuple[bytes, PackLabels]:
    return build()


@pytest.fixture(scope="module")
def profile() -> RecognitionProfile:
    return load_profile(PROFILE_PATH)


@pytest.fixture(scope="module")
def pack_path(pack, tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("pack") / "testpack.pdf"
    path.write_bytes(pack[0])
    return path


_COUNTER = 0


def _recognize(tmp_path: Path, data: bytes, profile: RecognitionProfile) -> ObservationSet:
    global _COUNTER
    _COUNTER += 1
    path = tmp_path / f"input-{_COUNTER}.pdf"
    path.write_bytes(data)
    return recognize_pdf(path, profile)


def _single_page(data: bytes, number: int) -> bytes:
    with pikepdf.open(io.BytesIO(data)) as pdf:
        for index in reversed(range(len(pdf.pages))):
            if index != number - 1:
                del pdf.pages[index]
        output = io.BytesIO()
        pdf.save(output, deterministic_id=True)
    return output.getvalue()


def _registrations(result: ObservationSet) -> dict[int, object]:
    return {
        int(item.source_page_id.rsplit(":", 1)[1]): item
        for item in result.observations
        if item.kind == "registration"
    }


def _zones(result: ObservationSet) -> dict[str, object]:
    return {
        item.engine.parameters["zone"]: item
        for item in result.observations
        if item.kind == "zone_text"
    }


def _max_corner_error(observation, box: tuple[float, float, float, float]) -> float:
    x0, y0, x1, y1 = box
    corners = ((x0, y0), (x1, y0), (x1, y1), (x0, y1))
    return max(
        math.dist(found, want) for found, want in zip(observation.location, corners, strict=True)
    )


def test_profile_matches_the_built_form_labels(pack, profile):
    """The committed profile stays in sync with the test pack's labels."""
    form = pack[1].sheets[FORM - 1]
    template = profile.zones
    assert template is not None
    assert tuple(template.page_size) == pytest.approx((PAGE_W, PAGE_H))
    for anchor, want in zip(template.anchors, form.anchors, strict=False):
        assert anchor.position == pytest.approx(want, abs=0.001)
    centers = [mark.center for mark in form.marks]
    for anchor, center in zip(template.anchors[4:], centers, strict=True):
        assert anchor.position == pytest.approx(center, abs=0.001)
    for zone, want in zip(template.zones, form.zones, strict=True):
        assert zone.name == want.name
        assert zone.box == pytest.approx(want.box, abs=0.001)


def test_mark_size_is_for_marks_only():
    text = {
        "name": "a",
        "kind": "text",
        "position": [10.0, 10.0],
        "text": "Rechnung",
        "mark_size": 17.0,
    }
    with pytest.raises(ValidationError, match="mark size"):
        RecognitionProfile.model_validate_json(
            json.dumps(
                {
                    "name": "p",
                    "revision": 1,
                    "zones": {
                        "page_size": [595, 842],
                        "anchors": [text],
                        "zones": [{"name": "z", "box": [0, 0, 1, 1]}],
                    },
                }
            )
        )


def test_digital_form_matches_and_reads_exact_values(pack, profile, pack_path):
    result = recognize_pdf(pack_path, profile)
    registrations = _registrations(result)
    assert set(registrations) == {1, 2, 3, 4, 5, 6}
    assert registrations[FORM].value == "matched"
    assert registrations[FORM].engine.parameters["turn"] == "0"
    assert registrations[FORM].review == ()
    for number in (1, 2, 3, 5, 6):
        assert registrations[number].value == "rejected"
        assert registrations[number].review
    zones = _zones(result)
    assert set(zones) == {zone.name for zone in pack[1].sheets[FORM - 1].zones}
    for zone in pack[1].sheets[FORM - 1].zones:
        observation = zones[zone.name]
        assert observation.source_page_id.endswith("page:4")
        assert observation.profile.revision == 1
        assert observation.value == zone.value
        assert _max_corner_error(observation, zone.box) < 1.0


@pytest.mark.parametrize(
    "name,distortion,turn",
    [
        ("shift", Distortion(shift=(8.0, 10.0)), "0"),
        ("skew3", Distortion(skew_degrees=3.0), "0"),
        ("upside-down", Distortion(upside_down=True, skew_degrees=-2.0), "180"),
        ("harsh", HARSH, "0"),
    ],
)
def test_scanned_form_matches_with_located_zones(pack, profile, tmp_path, name, distortion, turn):
    form = pack[1].sheets[FORM - 1]
    scan = simulate(_single_page(pack[0], FORM), [distortion])
    result = _recognize(tmp_path, scan, profile)
    registration = result.observations[0]
    assert registration.kind == "registration"
    assert registration.value == "matched"
    assert registration.engine.parameters["turn"] == turn
    # Similarity angles are clockwise-positive, the simulation's turn counterclockwise.
    expected_angle = -(distortion.skew_degrees + (180.0 if distortion.upside_down else 0.0))
    expected_skew = expected_angle - round(expected_angle / 90.0) * 90.0
    assert registration.skew_degrees == pytest.approx(expected_skew, abs=0.1)
    zones = _zones(result)
    assert set(zones) == {zone.name for zone in form.zones}
    for zone in form.zones:
        observation = zones[zone.name]
        expected = [
            distortion.map(corner, (PAGE_W, PAGE_H))
            for corner in (
                (zone.box[0], zone.box[1]),
                (zone.box[2], zone.box[1]),
                (zone.box[2], zone.box[3]),
                (zone.box[0], zone.box[3]),
            )
        ]
        error = max(
            math.dist(found, want)
            for found, want in zip(observation.location, expected, strict=True)
        )
        assert error <= ZONE_TOLERANCE_PT, f"{zone.name}: {error:.2f} pt"
        assert observation.value is None  # raster scan: no text layer
        assert observation.review == ("zone value requires OCR (#11)",)


def test_rotated_page_with_offset_cropbox_stays_correct(pack, profile, tmp_path):
    with pikepdf.open(io.BytesIO(_single_page(pack[0], FORM))) as pdf:
        page = pdf.pages[0]
        page.Rotate = 90
        page.CropBox = pikepdf.Array([25.0, 20.0, 570.2756, 821.8898])
        output = io.BytesIO()
        pdf.save(output, deterministic_id=True)
    result = _recognize(tmp_path, output.getvalue(), profile)
    registration = result.observations[0]
    assert registration.value == "matched"
    assert registration.raster.rotation_clockwise == 90
    zones = _zones(result)
    for zone in pack[1].sheets[FORM - 1].zones:
        observation = zones[zone.name]
        assert observation.value == zone.value
        assert _max_corner_error(observation, zone.box) < 1.0


@pytest.mark.parametrize("sheet", [TEXT_SHEET, 2, 3])
def test_wrong_templates_are_rejected_without_zone_values(pack, profile, tmp_path, sheet):
    for data in (
        _single_page(pack[0], sheet),
        simulate(_single_page(pack[0], sheet), [Distortion(shift=(8.0, 10.0), skew_degrees=1.5)]),
    ):
        result = _recognize(tmp_path, data, profile)
        assert [item.kind for item in result.observations] == ["registration"]
        registration = result.observations[0]
        assert registration.value == "rejected"
        assert registration.review


def test_text_anchor_registers_digitally_but_needs_a_text_layer(pack, profile, tmp_path):
    """A text anchor works on digital pages; a raster scan cannot provide it."""
    document = pdfium.PdfDocument(pack[0])
    text_page = document[FORM - 1].get_textpage()
    full = text_page.get_text_range()
    index = full.find("Musterrechnung")
    boxes = [text_page.get_charbox(i) for i in range(index, index + len("Musterrechnung"))]
    center = (
        sum((left + right) / 2 for left, _, right, _ in boxes) / len(boxes),
        PAGE_H - sum((bottom + top) / 2 for _, bottom, _, top in boxes) / len(boxes),
    )
    text_page.close()
    document.close()
    data = json.loads((PROFILE_PATH).read_text())
    data["zones"]["anchors"].append(
        {
            "name": "title",
            "kind": "text",
            "position": [round(center[0], 3), round(center[1], 3)],
            "text": "Musterrechnung",
            "search_radius": 48.0,
        }
    )
    with_profile = RecognitionProfile.model_validate_json(json.dumps(data))

    digital = _recognize(tmp_path, _single_page(pack[0], FORM), with_profile)
    assert digital.observations[0].value == "matched"
    assert len(_zones(digital)) == 6

    scan = _recognize(
        tmp_path,
        simulate(_single_page(pack[0], FORM), [Distortion(shift=(8.0, 10.0))]),
        with_profile,
    )
    assert [item.kind for item in scan.observations] == ["registration"]
    assert scan.observations[0].value == "rejected"
    assert any("anchor title not found" in reason for reason in scan.observations[0].review)


def _page_pdf(ops: list[str]) -> bytes:
    """A one-page A4 PDF running the given content-stream operators, testpack-style."""
    with pikepdf.Pdf.new() as pdf:
        font = pdf.make_indirect(
            pikepdf.Dictionary(
                Type=pikepdf.Name.Font,
                Subtype=pikepdf.Name.Type1,
                BaseFont=pikepdf.Name.Helvetica,
                Encoding=pikepdf.Name.WinAnsiEncoding,
            )
        )
        page = pdf.add_blank_page(page_size=(PAGE_W, PAGE_H))
        page.obj.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))
        page.obj.Contents = pdf.make_stream("\n".join(ops).encode("latin-1"))
        buffer = io.BytesIO()
        pdf.save(buffer, deterministic_id=True)
    return buffer.getvalue()


def _square_op(center: tuple[float, float], size: float) -> str:
    """A filled square, center in page-points/1 (y downward), as a content operator."""
    x, y = center[0] - size / 2, PAGE_H - center[1] - size / 2
    return f"0 g {x:.3f} {y:.3f} {size:.3f} {size:.3f} re f"


def _text_op(text: str, x: float, y: float, size: float) -> str:
    """One text run, baseline origin in page-points/1 (y downward)."""
    return f"0 g BT /F1 {size:g} Tf {x:.3f} {PAGE_H - y:.3f} Td ({text}) Tj ET"


def _zones_profile(anchors: list[dict], dpi: float = 200.0) -> RecognitionProfile:
    """A minimal valid profile with the given zone anchors and one dummy zone."""
    return RecognitionProfile.model_validate_json(
        json.dumps(
            {
                "name": "synthetic",
                "revision": 1,
                "dpi": dpi,
                "zones": {
                    "page_size": [PAGE_W, PAGE_H],
                    "anchors": anchors,
                    "zones": [{"name": "dummy", "box": [10.0, 10.0, 30.0, 30.0]}],
                    "max_residual": 4.0,
                },
            }
        )
    )


def test_a_symmetric_corner_profile_is_ambiguously_rejected(pack, tmp_path):
    """Four corner anchors alone cannot tell a page from its 180 degree twin (#9).

    The negative control of the review: a corners-only profile on the 180 degree
    symmetric corner set must reject with ambiguity, never silently read the zones at
    the wrong place. The form sheet and the text sheet share the corner anchors, so both
    are ambiguous; a wrong accept on the text sheet would read invented values.
    """
    data = json.loads(PROFILE_PATH.read_text())
    data["name"] = "testpack-corners"
    data["zones"]["anchors"] = data["zones"]["anchors"][:4]
    corners = RecognitionProfile.model_validate_json(json.dumps(data))
    for sheet in (FORM, TEXT_SHEET):
        result = _recognize(tmp_path, _single_page(pack[0], sheet), corners)
        assert [item.kind for item in result.observations] == ["registration"]
        registration = result.observations[0]
        assert registration.value == "rejected"
        assert "ambiguous registration" in registration.review
        assert registration.engine.parameters["turns_accepted"] == "0,180"


def test_overlapping_windows_with_one_square_reject_without_crashing(tmp_path):
    """One square in overlapping windows: components stay one-to-one, no crash (#9).

    Two anchors whose search windows overlap the same square would share the component,
    collapse the fit, and crash the worker job; the one-to-one assignment keeps the
    square with one anchor and rejects the attempt with the missing ones.
    """
    mark = {"kind": "mark", "mark_size": 17.0, "search_radius": 48.0}
    profile = _zones_profile(
        [
            {"name": "a", "position": [293.0, 400.0], **mark},
            {"name": "b", "position": [307.0, 400.0], **mark},
            {"name": "c", "position": [300.0, 408.0], **mark},
        ]
    )
    result = _recognize(tmp_path, _page_pdf([_square_op((300.0, 400.0), 17.0)]), profile)
    assert [item.kind for item in result.observations] == ["registration"]
    registration = result.observations[0]
    assert registration.value == "rejected"
    reasons = " ".join(registration.review)
    assert "anchor b not found" in reasons
    assert "anchor c not found" in reasons


def test_text_anchors_use_the_occurrence_inside_the_radius(tmp_path):
    """All occurrences of an anchor text count; several inside the radius are ambiguous."""
    ops = [
        _text_op("KENNUNG", 60.0, 100.0, 12.0),  # first occurrence, far outside
        _text_op("KENNUNG", 300.0, 300.0, 12.0),  # second occurrence, at the anchor
        _text_op("EINMAL", 300.0, 400.0, 12.0),
        _text_op("DREIFACH", 100.0, 500.0, 12.0),  # two occurrences inside the radius
        _text_op("DREIFACH", 170.0, 500.0, 12.0),
    ]
    text = {"kind": "text", "search_radius": 48.0}
    profile = _zones_profile(
        [
            {"name": "once", "position": [330.0, 396.0], "text": "EINMAL", **text},
            {"name": "twice", "position": [330.0, 296.0], "text": "KENNUNG", **text},
            {"name": "thrice", "position": [165.0, 496.0], "text": "DREIFACH", **text},
        ]
    )
    result = _recognize(tmp_path, _page_pdf(ops), profile)
    assert [item.kind for item in result.observations] == ["registration"]
    registration = result.observations[0]
    assert registration.value == "rejected"
    reasons = " ".join(registration.review)
    assert "anchor thrice ambiguous: 2 occurrences within the search radius" in reasons
    # The first KENNUNG occurrence is outside the radius; the second one matched.
    assert registration.location is not None and len(registration.location) == 2
    twice = registration.location[1]
    assert math.dist(twice, (330.0, 296.0)) < 6.0
    assert math.dist(twice, (90.0, 96.0)) > 150.0


def test_offset_mediabox_with_rotate90_keeps_values_and_text_anchors(pack, tmp_path):
    """An offset MediaBox plus /Rotate 90 keeps zone values and text anchors exact (#9)."""
    document = pdfium.PdfDocument(pack[0])
    text_page = document[FORM - 1].get_textpage()
    full = text_page.get_text_range()
    index = full.find("Musterrechnung")
    boxes = [text_page.get_charbox(i) for i in range(index, index + len("Musterrechnung"))]
    center = (
        sum((left + right) / 2 for left, _, right, _ in boxes) / len(boxes),
        PAGE_H - sum((bottom + top) / 2 for _, bottom, _, top in boxes) / len(boxes),
    )
    text_page.close()
    document.close()
    data = json.loads(PROFILE_PATH.read_text())
    data["zones"]["anchors"].append(
        {
            "name": "title",
            "kind": "text",
            "position": [round(center[0], 3), round(center[1], 3)],
            "text": "Musterrechnung",
            "search_radius": 48.0,
        }
    )
    profile = RecognitionProfile.model_validate_json(json.dumps(data))
    with pikepdf.open(io.BytesIO(_single_page(pack[0], FORM))) as pdf:
        page = pdf.pages[0]
        page.Rotate = 90
        page.MediaBox = pikepdf.Array([25.0, 20.0, 25.0 + PAGE_W, 20.0 + PAGE_H])
        page.CropBox = pikepdf.Array([25.0, 20.0, 25.0 + PAGE_W, 20.0 + PAGE_H])
        output = io.BytesIO()
        pdf.save(output, deterministic_id=True)
    result = _recognize(tmp_path, output.getvalue(), profile)
    registration = result.observations[0]
    assert registration.value == "matched"
    assert registration.raster.rotation_clockwise == 90
    assert registration.review == ()
    zones = _zones(result)
    assert set(zones) == {zone.name for zone in pack[1].sheets[FORM - 1].zones}
    shift = (-25.0, 20.0)  # the content keeps its place; the MediaBox origin moved
    for zone in pack[1].sheets[FORM - 1].zones:
        observation = zones[zone.name]
        assert observation.value == zone.value
        corners = (
            (zone.box[0] + shift[0], zone.box[1] + shift[1]),
            (zone.box[2] + shift[0], zone.box[1] + shift[1]),
            (zone.box[2] + shift[0], zone.box[3] + shift[1]),
            (zone.box[0] + shift[0], zone.box[3] + shift[1]),
        )
        error = max(
            math.dist(found, want)
            for found, want in zip(observation.location, corners, strict=True)
        )
        assert error < 1.0


def test_mark_search_work_stays_bounded_at_the_maximum_profile_settings(pack, tmp_path):
    """8 anchors, radius 144, 300 DPI: the page-wide scan keeps the work bounded (#9).

    The previous design visited about 46 million pixels per page in this configuration;
    the reduced page-wide scan plus small refinement windows stays far below the bound,
    deterministically (the count is exact work, not a timing).
    """
    data = json.loads(PROFILE_PATH.read_text())
    data["dpi"] = 300.0
    for anchor in data["zones"]["anchors"]:
        anchor["search_radius"] = 144.0
    data["zones"]["anchors"].append(
        {
            "name": "extra",
            "kind": "mark",
            "position": [297.0, 620.0],
            "mark_size": 17.0079,
            "search_radius": 144.0,
        }
    )
    profile = RecognitionProfile.model_validate_json(json.dumps(data))
    result = _recognize(tmp_path, _single_page(pack[0], FORM), profile)
    registration = result.observations[0]
    assert 0 < int(registration.engine.parameters["mark_search_pixels"]) < 150_000
