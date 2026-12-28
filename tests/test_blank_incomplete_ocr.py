"""An OCR result that did not finish is doubt, not "nothing read".

blank_pages.py states the rule as one-sided: "every doubt keeps the page". A page whose OCR
ended in WORKER_TIMEOUT or RESOURCE_LIMIT carries a text_source with status "incomplete" and no
ocr_text lines. The blank rule must not read that as "recognition found nothing".
"""

from types import SimpleNamespace

import pikepdf
import pytest

from iceshelf_capture.blank_pages import is_blank
from iceshelf_capture.models_blank import BlankPolicy, InkSet, PageInk
from iceshelf_capture.models_observation import (
    Engine,
    Observation,
    ObservationSet,
    ProfileRef,
    TextSource,
)
from iceshelf_capture.models_recognition import (
    GeometryRules,
    OCRRules,
    RecognitionProfile,
    profile_digest,
)
from iceshelf_capture.proposals import propose
from iceshelf_capture.publication import sha256
from tests.rasters import LETTER

ENGINE = Engine(name="tesseract", version="5")


def _case(tmp_path, status, review, *, geometry=None, unknown_orientation=()):
    path = tmp_path / "input.pdf"
    with pikepdf.Pdf.new() as document:
        for _ in range(2):
            document.add_blank_page(page_size=(200, 300))
        document.save(path)
    digest = sha256(path.read_bytes())
    profile = RecognitionProfile(
        name="ocr", revision=1, ocr=OCRRules(languages=("deu",)), geometry=geometry
    )
    ref = ProfileRef(name=profile.name, revision=profile.revision)

    def source(page, text_source, review=()):
        return Observation(
            kind="text_source",
            source_page_id=f"sha256:{digest}:page:{page}",
            source_sha256=digest,
            profile=ref,
            engine=ENGINE,
            raster=None if text_source.status == "incomplete" else LETTER,
            text_source=text_source,
            review=review,
        )

    complete = TextSource(
        page_class="scanned",
        character_count=0,
        image_coverage=1.0,
        decision="ocr",
        status="complete",
    )
    second = (
        complete
        if status == "complete"
        else TextSource(
            page_class=None,
            character_count=None,
            image_coverage=None,
            decision="ocr",
            status="incomplete",
        )
    )
    observations = ObservationSet(
        operation="recognize",
        source_sha256=digest,
        profile=ref,
        profile_sha256=profile_digest(profile),
        pages=(1, 2),
        observations=(
            source(1, complete),
            Observation(
                kind="ocr_text",
                source_page_id=f"sha256:{digest}:page:1",
                source_sha256=digest,
                profile=ref,
                engine=ENGINE,
                raster=LETTER,
                value="Rechnung 4711",
                confidence=0.95,
                location=((1.0, 1.0), (2.0, 1.0), (2.0, 2.0), (1.0, 2.0)),
            ),
            *(
                Observation(
                    kind="orientation",
                    source_page_id=f"sha256:{digest}:page:{page}",
                    source_sha256=digest,
                    profile=ref,
                    engine=ENGINE,
                    raster=LETTER,
                    review=("Orientation unknown or below minimum OSD confidence",),
                )
                for page in unknown_orientation
            ),
            source(2, second, review),
        ),
    )
    ink = InkSet(
        source_sha256=digest,
        engine=Engine(name="pdfium", version="1"),
        pages=(
            PageInk(
                source_page_id=f"sha256:{digest}:page:1",
                background=251,
                ink_share=0.04,
                largest_extent_px=None,
                text_chars=0,
                annotations=0,
            ),
            # Within the calibrated corpus policy: a speck-sized amount of ink.
            PageInk(
                source_page_id=f"sha256:{digest}:page:2",
                background=251,
                ink_share=0.0004,
                largest_extent_px=6,
                text_chars=0,
                annotations=0,
            ),
        ),
    )
    policy = BlankPolicy(min_background=200, max_ink_share=0.0006, max_extent_px=8)
    return propose([path], [observations], profile, blank_policy=policy, ink_sets=[ink])


def test_control_a_page_with_finished_ocr_and_no_text_is_blank(tmp_path):
    result = _case(tmp_path, "complete", ())
    assert [a.source_page_id for a in result.actions if a.operation == "exclude"] == [
        "input-1:page:2"
    ]


def test_a_page_whose_ocr_did_not_finish_is_not_excluded_as_blank(tmp_path):
    result = _case(tmp_path, "incomplete", ("WORKER_TIMEOUT",))
    excluded = [a.source_page_id for a in result.actions if a.operation == "exclude"]
    assert excluded == [], (
        f"page excluded as blank although its OCR status is incomplete: {excluded}; "
        f"proposal status {result.status!r}"
    )


def test_a_page_whose_ocr_reported_a_doubt_is_not_excluded_as_blank(tmp_path):
    result = _case(tmp_path, "complete", ("OCR line bound exceeded",))
    assert [a for a in result.actions if a.operation == "exclude"] == []


@pytest.mark.parametrize(
    ("kind", "value"), [("ocr_text", "."), ("zone_text", ""), ("zone_text", None)]
)
def test_a_doubtful_line_or_zone_keeps_the_page(kind, value):
    policy = BlankPolicy(min_background=200, max_ink_share=0.0006, max_extent_px=8)
    record = PageInk(
        source_page_id=f"sha256:{'a' * 64}:page:1",
        background=251,
        ink_share=0.0004,
        largest_extent_px=6,
        text_chars=0,
        annotations=0,
    )
    common = {"kind": kind, "value": value, "text_source": None}
    assert is_blank(policy, record, [SimpleNamespace(**common, review=())])
    assert not is_blank(policy, record, [SimpleNamespace(**common, review=("Low confidence",))])


def test_an_unknown_orientation_alone_does_not_keep_a_blank_page(tmp_path):
    """Orientation detection needs text, so every truly blank page reports it as unknown."""
    geometry = GeometryRules(orientation=True, skew=False)
    result = _case(tmp_path, "complete", (), geometry=geometry, unknown_orientation=(2,))
    assert [a.source_page_id for a in result.actions if a.operation == "exclude"] == [
        "input-1:page:2"
    ]
