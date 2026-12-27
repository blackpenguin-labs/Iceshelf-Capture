"""Child-only Tesseract 5 C API. No subprocess, model downloads, or native parent imports."""

import ctypes as C
import os
from dataclasses import dataclass

from PIL import Image

from iceshelf_capture.errors import CaptureError
from iceshelf_capture.models_observation import Engine
from iceshelf_capture.ocr_data import ENGINE_FAILED, language_data
from iceshelf_capture.ocr_limits import MAX_LINE_TEXT, MAX_LINES, MAX_PAGE_TEXT, OVERFLOW


@dataclass(frozen=True)
class Line:
    text: str
    box: tuple[int, int, int, int]
    confidence: float


class Tesseract:
    def __init__(self, languages: tuple[str, ...], *, orientation: bool = False):
        # Defense in depth: _worker also sets this before any native import.
        os.environ["OMP_THREAD_LIMIT"] = "1"
        directory, hashes = language_data(languages)
        if orientation:
            _, osd_hash = language_data(("osd",))
            hashes.update(osd_hash)
        try:
            self.lib = C.CDLL("libtesseract.so.5")
            self._signatures()
        except (OSError, AttributeError):
            # The library is not installed, or it is not the one this binding knows.
            raise CaptureError(ENGINE_FAILED) from None
        self.engine = Engine(
            name="tesseract",
            version=self.lib.TessVersion().decode(),
            parameters={"languages": "+".join(languages), **hashes},
        )
        self.handle = self.lib.TessBaseAPICreate()
        if not self.handle:
            raise MemoryError
        if self.lib.TessBaseAPIInit3(
            self.handle, str(directory).encode(), "+".join(languages).encode()
        ):
            self.close()
            raise CaptureError(ENGINE_FAILED)

    def _signatures(self) -> None:
        ptr, integer = C.c_void_p, C.c_int
        signatures = {
            "TessVersion": (C.c_char_p, []),
            "TessBaseAPICreate": (ptr, []),
            "TessBaseAPIInit3": (integer, [ptr, C.c_char_p, C.c_char_p]),
            "TessBaseAPISetImage": (None, [ptr, ptr, integer, integer, integer, integer]),
            "TessBaseAPISetSourceResolution": (None, [ptr, integer]),
            "TessBaseAPISetPageSegMode": (None, [ptr, integer]),
            "TessBaseAPIRecognize": (integer, [ptr, ptr]),
            "TessBaseAPIGetIterator": (ptr, [ptr]),
            "TessBaseAPIDetectOrientationScript": (
                integer,
                [
                    ptr,
                    C.POINTER(integer),
                    C.POINTER(C.c_float),
                    C.POINTER(ptr),
                    C.POINTER(C.c_float),
                ],
            ),
            "TessBaseAPIAnalyseLayout": (ptr, [ptr]),
            "TessPageIteratorOrientation": (
                None,
                [
                    ptr,
                    C.POINTER(integer),
                    C.POINTER(integer),
                    C.POINTER(integer),
                    C.POINTER(C.c_float),
                ],
            ),
            "TessPageIteratorDelete": (None, [ptr]),
            "TessPageIteratorNext": (integer, [ptr, integer]),
            "TessResultIteratorGetPageIterator": (ptr, [ptr]),
            "TessResultIteratorNext": (integer, [ptr, integer]),
            "TessResultIteratorGetUTF8Text": (ptr, [ptr, integer]),
            "TessResultIteratorConfidence": (C.c_float, [ptr, integer]),
            "TessPageIteratorBoundingBox": (integer, [ptr, integer, *([C.POINTER(integer)] * 4)]),
            "TessResultIteratorDelete": (None, [ptr]),
            "TessDeleteText": (None, [ptr]),
            "TessBaseAPIClearAdaptiveClassifier": (None, [ptr]),
            "TessBaseAPIEnd": (None, [ptr]),
            "TessBaseAPIDelete": (None, [ptr]),
        }
        for name, (result, args) in signatures.items():
            function = getattr(self.lib, name)
            function.restype, function.argtypes = result, args

    def close(self) -> None:
        if self.handle:
            self.lib.TessBaseAPIEnd(self.handle)
            self.lib.TessBaseAPIDelete(self.handle)
            self.handle = None

    def _image(self, image: Image.Image, dpi: float, mode: int):
        self.lib.TessBaseAPIClearAdaptiveClassifier(self.handle)
        raw = C.create_string_buffer(image.convert("L").tobytes())
        self.lib.TessBaseAPISetImage(self.handle, raw, image.width, image.height, 1, image.width)
        self.lib.TessBaseAPISetSourceResolution(self.handle, round(dpi))
        self.lib.TessBaseAPISetPageSegMode(self.handle, mode)
        return raw  # caller retains the pixel buffer until the native operation finishes

    def orientation(self, image: Image.Image, dpi: float):
        raw = self._image(image, dpi, 0)  # OSD only
        degrees, confidence = C.c_int(), C.c_float()
        script, script_confidence = C.c_void_p(), C.c_float()
        try:
            ok = self.lib.TessBaseAPIDetectOrientationScript(
                self.handle,
                C.byref(degrees),
                C.byref(confidence),
                C.byref(script),
                C.byref(script_confidence),
            )
            # C API returns clockwise orientation of the input, not the correction.
            return ((360 - degrees.value) % 360, max(0.0, confidence.value)) if ok else (None, None)
        finally:
            # Despite capi.h's ownership comment, Tesseract 5.5.3 returns an internal
            # script-table pointer: deleting it corrupts the heap at handle close.
            # Keep the opaque pointer borrowed; see the #12a review session evidence.
            del raw

    def skew(self, image: Image.Image, dpi: float):
        import math

        raw = self._image(image, dpi, 3)
        iterator = self.lib.TessBaseAPIAnalyseLayout(self.handle)
        try:
            measurements = []
            while iterator:
                box = [C.c_int() for _ in range(4)]
                if self.lib.TessPageIteratorBoundingBox(iterator, 2, *(C.byref(v) for v in box)):
                    orientation, direction, order = C.c_int(), C.c_int(), C.c_int()
                    angle = C.c_float()
                    self.lib.TessPageIteratorOrientation(
                        iterator,
                        C.byref(orientation),
                        C.byref(direction),
                        C.byref(order),
                        C.byref(angle),
                    )
                    x0, y0, x1, y1 = (v.value for v in box)
                    # Each text line weights its block's angle by its bounding-box area.
                    measurements.append((-math.degrees(angle.value), max(1, (x1 - x0) * (y1 - y0))))
                if not self.lib.TessPageIteratorNext(iterator, 2):
                    break
            # Lower weighted median: first angle reaching half the total line-box area.
            halfway = sum(weight for _, weight in measurements) / 2
            cumulative = 0
            for angle, weight in sorted(measurements):
                cumulative += weight
                if cumulative >= halfway:
                    return angle
            return None
        finally:
            if iterator:
                self.lib.TessPageIteratorDelete(iterator)
            del raw

    def read(
        self, image: Image.Image, dpi: float, *, zone: bool = False
    ) -> tuple[list[Line], tuple[str, ...]]:
        """RIL_TEXTLINE confidence is Tesseract's mean word confidence, not a probability."""
        lib, handle = self.lib, self.handle
        lib.TessBaseAPIClearAdaptiveClassifier(handle)
        raw = C.create_string_buffer(image.convert("L").tobytes())
        lib.TessBaseAPISetImage(handle, raw, image.width, image.height, 1, image.width)
        lib.TessBaseAPISetSourceResolution(handle, round(dpi))
        lib.TessBaseAPISetPageSegMode(handle, 6 if zone else 3)  # block / automatic, no OSD
        if lib.TessBaseAPIRecognize(handle, None):
            raise CaptureError("OCR recognition failed.")
        iterator = lib.TessBaseAPIGetIterator(handle)
        if not iterator:
            return [], ()
        lines, reasons, total = [], (), 0
        try:
            while True:
                page_iterator = lib.TessResultIteratorGetPageIterator(iterator)
                box = [C.c_int() for _ in range(4)]
                valid = lib.TessPageIteratorBoundingBox(
                    page_iterator, 2, *(C.byref(v) for v in box)
                )
                text_ptr = lib.TessResultIteratorGetUTF8Text(iterator, 2)
                try:
                    # Cap the Python allocation even if native output is unexpectedly large.
                    text_bytes = bytearray()
                    if text_ptr:
                        view = C.cast(text_ptr, C.POINTER(C.c_ubyte))
                        for index in range(MAX_LINE_TEXT * 4 + 1):
                            if not view[index]:
                                break
                            text_bytes.append(view[index])
                    text = text_bytes.decode("utf-8", errors="replace").strip()
                finally:
                    if text_ptr:
                        lib.TessDeleteText(text_ptr)
                if valid and text:
                    if (
                        len(lines) >= MAX_LINES
                        or len(text) > MAX_LINE_TEXT
                        or total + len(text) > MAX_PAGE_TEXT
                    ):
                        reasons = (OVERFLOW,)
                        break
                    total += len(text)
                    confidence = max(
                        0.0, min(1.0, lib.TessResultIteratorConfidence(iterator, 2) / 100)
                    )
                    lines.append(Line(text, tuple(v.value for v in box), confidence))
                if not lib.TessResultIteratorNext(iterator, 2):
                    break
        finally:
            lib.TessResultIteratorDelete(iterator)
        return lines, reasons
