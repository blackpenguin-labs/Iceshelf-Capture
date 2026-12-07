"""Located code observations, format policy, and decoder failures on synthetic pages."""

from pathlib import Path

import pytest
import zxingcpp
from PIL import Image, ImageDraw

from corpus.scansim import Distortion, simulate
from corpus.testpack import build
from iceshelf_capture.geometry import RasterGeometry
from iceshelf_capture.models_observation import ProfileRef
from iceshelf_capture.models_recognition import CodeRules, RecognitionProfile
from iceshelf_capture.native_codes import detect_codes
from iceshelf_capture.proposals import propose
from iceshelf_capture.recognition import recognize_pdf
from iceshelf_capture.recognition_context import PageContext


def profile(symbologies=("QRCode", "DataMatrix", "Code128", "EAN13", "Code39")):
    return RecognitionProfile(
        name="codes", revision=1, dpi=300.0, codes=CodeRules(symbologies=symbologies)
    )


@pytest.mark.parametrize("scan", [False, True])
def test_testpack_values_symbologies_and_locations(tmp_path: Path, scan):
    data, labels = build()
    distortion = Distortion(skew_degrees=1.5, noise_amplitude=4.0)
    path = tmp_path / "pack.pdf"
    path.write_bytes(simulate(data, [distortion]) if scan else data)
    result = recognize_pdf(path, profile())
    for sheet in labels.sheets:
        for code in sheet.codes:
            matches = [
                o
                for o in result.observations
                if o.value == code.value
                and o.symbology == code.symbology
                and o.source_page_id.endswith(f":page:{sheet.sheet_number}")
            ]
            assert len(matches) == 1, code
            obs = matches[0]
            assert obs.coordinate_basis == "page-points/1"
            assert obs.raster and obs.engine.name == "zxing-cpp" and obs.engine.version
            assert len(obs.location) == 4
            center = tuple(sum(p[i] for p in obs.location) / 4 for i in (0, 1))
            x0, y0, x1, y1 = code.box
            expected = ((x0 + x1) / 2, (y0 + y1) / 2)
            if scan:
                expected = distortion.map(expected, labels.page_size)
            if code.symbology in ("QRCode", "DataMatrix"):
                assert center == pytest.approx(expected, abs=3.0)
            else:
                assert center[0] == pytest.approx(expected[0], abs=3.0)
                assert abs(center[1] - expected[1]) <= (y1 - y0) / 2 + 3


def test_symbology_filter(tmp_path: Path):
    path = tmp_path / "pack.pdf"
    path.write_bytes(build()[0])
    result = recognize_pdf(path, profile(("DataMatrix",)))
    assert len(result.observations) == 3
    assert {o.symbology for o in result.observations} == {"DataMatrix"}


def test_damaged_code_retains_location_and_safe_review(tmp_path):
    barcode = zxingcpp.create_barcode("SPCAP:SEP:v2", zxingcpp.BarcodeFormat.QRCode)
    pixels = memoryview(zxingcpp.write_barcode_to_image(barcode, scale=12))
    image = Image.frombytes("L", (pixels.shape[1], pixels.shape[0]), bytes(pixels))
    w, h = image.size
    ImageDraw.Draw(image).rectangle((w * 0.4, h * 0.4, w * 0.62, h * 0.62), fill=255)
    geometry = RasterGeometry(
        media_box=(0.0, 0.0, float(w), float(h)),
        crop_box=(0.0, 0.0, float(w), float(h)),
        rotation_clockwise=0,
        dpi=72.0,
        width_px=w,
        height_px=h,
    )
    context = PageContext(
        1,
        "sha256:" + "a" * 64 + ":page:1",
        "a" * 64,
        profile(("QRCode",)),
        ProfileRef(name="codes", revision=1),
    )
    result = detect_codes(image, geometry, context)
    assert len(result) == 1
    assert result[0].value is None
    assert result[0].location
    assert result[0].review == ("unreadable code: Checksum",)
    assert "SPCAP" not in str(result[0].review)
    path = tmp_path / "damaged.pdf"
    image.save(path, "PDF", resolution=300.0)
    selected = profile(("QRCode",))
    observed = recognize_pdf(path, selected)
    proposal = propose([path], [observed], selected)
    assert proposal.status == "review_required"
    assert {item.reason for item in proposal.review} == {"unreadable_separator_candidate"}
    assert proposal.layout is None
