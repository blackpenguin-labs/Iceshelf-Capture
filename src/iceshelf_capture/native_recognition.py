"""Child-only recognition job: render each requested page once and run the profile's readers.

Never import this module in the parent process. Readers return observations only; they never
change a document. Codes come from ``native_codes`` (#8), zones from ``native_zones`` (#9).
"""

from pathlib import Path

import pypdfium2 as pdfium

from iceshelf_capture import native_codes, native_zones
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.models_observation import ObservationSet, ProfileRef
from iceshelf_capture.models_recognition import profile_digest
from iceshelf_capture.native_raster import (
    RasterBudget,
    open_document,
    render_page,
    resolve_boxes,
)
from iceshelf_capture.pdf_io import _snapshot
from iceshelf_capture.publication import sha256
from iceshelf_capture.recognition_context import PageContext
from iceshelf_capture.worker_protocol import WorkerRequest


def recognize(request: WorkerRequest) -> ObservationSet:
    profile = request.profile
    assert profile is not None
    data = _snapshot(Path(request.input_path))
    digest = sha256(data)
    ref = ProfileRef(name=profile.name, revision=profile.revision)
    try:
        document = open_document(data)
    except pdfium.PdfiumError:
        raise CaptureError("The PDF was rejected by the renderer.") from None
    observations = []
    budget = RasterBudget()
    engine = osd = layout = None
    try:
        from iceshelf_capture.native_tesseract import Tesseract

        rules = profile.geometry
        if profile.ocr:
            engine = (
                Tesseract(profile.ocr.languages, orientation=True)
                if rules and rules.orientation
                else Tesseract(profile.ocr.languages)
            )
        if rules and rules.orientation:
            osd = Tesseract(("osd",))
        if rules and rules.skew:
            layout = engine if engine is not None else Tesseract(("eng",))
        if request.pages[-1] > len(document):
            raise CaptureError("Requested page does not exist.")
        boxes = resolve_boxes(data, request.pages)
        for number in request.pages:
            context = PageContext(
                page_number=number,
                page_id=f"sha256:{digest}:page:{number}",
                source_sha256=digest,
                profile=profile,
                profile_ref=ref,
            )
            image, geometry = render_page(
                document, number, profile.dpi, budget, boxes=boxes[number]
            )
            upright, correction = image, 0
            if rules:
                from iceshelf_capture.native_geometry import observe

                found, upright, correction = observe(image, geometry, context, osd, layout)
                observations.extend(found)
            if engine is not None:
                from iceshelf_capture.native_ocr import read_page

                observations.extend(
                    read_page(document, upright, geometry, context, engine, orientation=correction)
                )
            if profile.codes is not None:
                observations.extend(native_codes.detect_codes(image, geometry, context))
            zones = profile.zones
            if zones is not None and (zones.pages is None or number in zones.pages):
                observations.extend(
                    native_zones.read_zones(
                        document,
                        image,
                        geometry,
                        context,
                        engine,
                        upright=upright,
                        orientation=correction,
                    )
                )
    finally:
        if layout is not None and layout is not engine:
            layout.close()
        if osd is not None:
            osd.close()
        if engine is not None:
            engine.close()
        document.close()
    return ObservationSet(
        operation="recognize",
        source_sha256=digest,
        profile=ref,
        profile_sha256=profile_digest(profile),
        pages=request.pages,
        observations=tuple(observations),
    )
