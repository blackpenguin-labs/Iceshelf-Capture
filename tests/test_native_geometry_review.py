"""Deterministic C-API iterator and ownership regression fixtures."""

import ctypes as C
import math
from types import SimpleNamespace

import pytest
from PIL import Image

from iceshelf_capture.native_tesseract import Tesseract


class LayoutFixture:
    """Two blocks exposed as text-line positions, including non-text blocks."""

    def __init__(self, positions):
        self.positions = positions
        self.index = 0
        self.deleted = []

    def TessBaseAPIAnalyseLayout(self, handle):
        return 123

    def TessPageIteratorBoundingBox(self, iterator, level, *out):
        box, _ = self.positions[self.index]
        if box is None:
            return 0
        for target, value in zip(out, box, strict=True):
            C.cast(target, C.POINTER(C.c_int))[0] = value
        return 1

    def TessPageIteratorOrientation(self, iterator, orientation, direction, order, angle):
        C.cast(angle, C.POINTER(C.c_float))[0] = -math.radians(self.positions[self.index][1])

    def TessPageIteratorNext(self, iterator, level):
        assert level == 2
        self.index += 1
        return self.index < len(self.positions)

    def TessPageIteratorDelete(self, iterator):
        self.deleted.append(iterator)


def detector(lib):
    engine = Tesseract.__new__(Tesseract)
    engine.lib, engine.handle = lib, 1
    engine._image = lambda *args: b"pixels"
    return engine


@pytest.mark.parametrize("header", [(0, 0, 100, 10), None])
def test_whole_page_skew_uses_later_body_lines(header):
    lib = LayoutFixture(
        [
            (header, 0),
            ((0, 100, 1000, 150), 2.5),
            ((0, 160, 1000, 210), 2.5),
            ((0, 220, 1000, 270), 2.5),
        ]
    )
    assert detector(lib).skew(Image.new("L", (1, 1)), 300) == pytest.approx(2.5)
    assert lib.index == 4
    assert lib.deleted == [123]


@pytest.mark.parametrize("outcome", [True, False, "raise"])
def test_osd_script_pointer_is_opaque_and_borrowed(outcome):
    allocation = C.create_string_buffer(b"Latin")
    address = C.addressof(allocation)
    freed = []

    def detect(handle, degrees, confidence, script, script_confidence):
        assert isinstance(script._obj, C.c_void_p)
        C.cast(script, C.POINTER(C.c_void_p))[0] = address
        if outcome == "raise":
            raise RuntimeError("native wrapper failure")
        return outcome

    lib = SimpleNamespace(
        TessBaseAPIDetectOrientationScript=detect,
        TessDeleteText=lambda pointer: freed.append(pointer.value),
    )
    engine = detector(lib)
    if outcome == "raise":
        with pytest.raises(RuntimeError):
            engine.orientation(Image.new("L", (1, 1)), 300)
    else:
        engine.orientation(Image.new("L", (1, 1)), 300)
    assert freed == []  # Installed 5.5.3 owns this pointer; freeing double-frees at close.


@pytest.mark.parametrize("angle", [-45.000001, 45.000001, -46.0, 46.0, float("nan"), float("inf")])
def test_skew_range_is_review_not_worker_crash(angle):
    from iceshelf_capture.models_observation import Engine, ProfileRef
    from iceshelf_capture.models_recognition import GeometryRules, RecognitionProfile
    from iceshelf_capture.native_geometry import observe

    policy = RecognitionProfile(
        name="range", revision=1, geometry=GeometryRules(orientation=False, max_skew_degrees=45.0)
    )
    context = SimpleNamespace(
        profile=policy,
        page_id=f"sha256:{'a' * 64}:page:1",
        source_sha256="a" * 64,
        profile_ref=ProfileRef(name="range", revision=1),
    )
    layout = SimpleNamespace(engine=Engine(name="tesseract", version="test"), skew=lambda *a: angle)
    from iceshelf_capture.geometry import RasterGeometry

    geometry = RasterGeometry(
        media_box=(0.0, 0.0, 72.0, 72.0),
        crop_box=(0.0, 0.0, 72.0, 72.0),
        rotation_clockwise=0,
        dpi=300.0,
        width_px=300,
        height_px=300,
    )
    items, _, _ = observe(Image.new("L", (1, 1)), geometry, context, None, layout)
    measured = items[0]
    if math.isfinite(angle) and abs(angle) < 45.00001:
        assert measured.skew_degrees == math.copysign(45.0, angle)
    else:
        assert measured.skew_degrees is None
        assert measured.review == ("Skew outside supported range [-45, 45]",)


def test_whole_page_without_lines_is_null():
    lib = LayoutFixture([(None, 0), (None, 0)])
    assert detector(lib).skew(Image.new("L", (1, 1)), 300) is None
    assert lib.deleted == [123]
