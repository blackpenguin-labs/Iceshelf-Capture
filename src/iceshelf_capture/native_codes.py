"""Child-only ZXing reader. Never import this module in a parent adapter."""

import math
from importlib.metadata import version

import zxingcpp
from PIL import Image

from iceshelf_capture.geometry import RasterGeometry, quad_to_points
from iceshelf_capture.models_observation import Engine, Observation
from iceshelf_capture.recognition_context import PageContext

# Bounds one page's share of the 8 MiB worker response; noise can produce many candidates.
MAX_CODES_PER_PAGE = 64
TRUNCATED = "code candidates truncated"
# Passed explicitly and recorded verbatim, so provenance never depends on library defaults.
READER_OPTIONS = {"try_rotate": True, "try_downscale": True, "try_invert": True}


def detect_codes(
    image: Image.Image, geometry: RasterGeometry, context: PageContext
) -> list[Observation]:
    """Decode only enabled formats, retaining located decoder failures for review."""
    rules = context.profile.codes
    if rules is None:
        return []
    formats = {name: getattr(zxingcpp.BarcodeFormat, name) for name in rules.symbologies}
    engine = Engine(
        name="zxing-cpp",
        version=version("zxing-cpp"),
        parameters={
            "formats": ",".join(formats),
            "return_errors": "true",
            "text_mode": "Plain",
            "max_codes_per_page": str(MAX_CODES_PER_PAGE),
            **{key: str(value).lower() for key, value in READER_OPTIONS.items()},
        },
    )
    results = zxingcpp.read_barcodes(
        image,
        formats=list(formats.values()),
        return_errors=True,
        text_mode=zxingcpp.TextMode.Plain,
        **READER_OPTIONS,
    )
    # Valid symbols first, so a cap never drops a decoded code in favor of a failed candidate.
    results = sorted(results, key=lambda result: not result.valid)
    truncated = len(results) > MAX_CODES_PER_PAGE
    results = results[:MAX_CODES_PER_PAGE]
    observations = []
    for index, result in enumerate(results):
        symbology = next((name for name, fmt in formats.items() if result.format == fmt), None)
        if symbology is None:
            continue
        pos = result.position
        corners = quad_to_points(
            geometry,
            tuple(
                (float(p.x), float(p.y))
                for p in (pos.top_left, pos.top_right, pos.bottom_right, pos.bottom_left)
            ),
        )
        # Rotation is undone by geometry; normalize polygon order in page space as well.
        cx, cy = (sum(p[i] for p in corners) / 4 for i in (0, 1))
        ordered = sorted(corners, key=lambda p: math.atan2(p[1] - cy, p[0] - cx))
        start = min(range(4), key=lambda i: sum(ordered[i]))
        location = tuple(ordered[start:] + ordered[:start])
        review = ()
        if not result.valid:
            kind = result.error.type.name if result.error else "unknown"
            review = (f"unreadable code: {kind}",)
        if truncated and index == len(results) - 1:
            review = (*review, TRUNCATED)
        observations.append(
            Observation(
                kind="code",
                source_page_id=context.page_id,
                source_sha256=context.source_sha256,
                profile=context.profile_ref,
                engine=engine,
                raster=geometry,
                location=location,
                value=result.text if result.valid else None,
                symbology=symbology,
                review=review,
            )
        )
    return observations
