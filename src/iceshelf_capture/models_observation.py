"""Versioned recognition observations (observation/1): proposals, never changes (S1c).

An observation records what an engine saw on one source page instance: a code, a zone value,
OCR text, or a skew angle, with its location in ``page-points/1`` and full provenance.
Boundaries, exclusions, or rotations follow from observations only through an explicit,
profile-bound plan. Contradictions and low confidence are recorded as review reasons.
"""

from typing import Annotated, Literal

from pydantic import Field, StringConstraints, model_validator

from iceshelf_capture.geometry import Point, RasterGeometry
from iceshelf_capture.models import Record
from iceshelf_capture.ocr_limits import MAX_PAGE_TEXT

Text = Annotated[str, StringConstraints(max_length=65536)]
Name = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/+-]{0,127}$")]
Sha256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class Engine(Record):
    name: Name
    version: Name
    # e.g. tessdata model hashes or symbology settings; values are short provenance strings.
    parameters: dict[Name, Annotated[str, StringConstraints(max_length=256)]] = {}


class ProfileRef(Record):
    name: Name
    revision: Annotated[int, Field(ge=1)]


class TextSource(Record):
    page_class: Literal["native", "hybrid", "scanned", "empty"] | None
    character_count: int | None = Field(ge=0)
    image_coverage: float | None = Field(ge=0, le=1)
    decision: Literal["ocr", "text_layer"]
    status: Literal["complete", "incomplete", "not_required"]
    orientation_applied: Literal[0, 90, 180, 270] = 0

    @model_validator(mode="after")
    def _measured(self) -> "TextSource":
        unknown = (self.page_class, self.character_count, self.image_coverage)
        if any(value is None for value in unknown) and not (
            all(value is None for value in unknown) and self.status == "incomplete"
        ):
            raise ValueError("Only an incomplete worker failure may have unknown measurements.")
        if self.page_class is not None:
            expected = (
                ("hybrid" if self.image_coverage >= 0.5 else "native")
                if self.character_count
                else ("scanned" if self.image_coverage >= 0.5 else "empty")
            )
            if self.page_class != expected:
                raise ValueError("Page class must agree with measured values.")
        if (self.decision == "ocr" and self.status == "not_required") or (
            self.decision == "text_layer" and self.status == "complete"
        ):
            raise ValueError("Text source status must agree with the OCR decision.")
        return self


class OrientationReading(Record):
    """What OCR read on the displayed page after a clockwise turn (#85)."""

    degrees: Literal[0, 90, 180, 270]
    # Letters and digits in lines wider than tall, and in lines taller than wide.
    characters: int = Field(ge=0)
    crosswise_characters: int = Field(ge=0)
    # Mean OCR confidence of the upright lines, weighted by their letters and digits.
    confidence: Annotated[float, Field(ge=0, le=1)] | None
    # OCR hit its output bound, so the measurements cover only a part of the page.
    truncated: bool = False

    @model_validator(mode="after")
    def _measured(self) -> "OrientationReading":
        if (self.confidence is None) != (self.characters == 0):
            raise ValueError("A reading has a confidence exactly when it has characters.")
        if self.characters + self.crosswise_characters > MAX_PAGE_TEXT:
            raise ValueError("A reading exceeds the text bound of one OCR pass.")
        return self


class OrientationComparison(Record):
    """Evidence that decides, or does not decide, an uncertain OSD result (#85)."""

    rule: Literal["ocr-comparison/1"] = "ocr-comparison/1"
    readings: tuple[OrientationReading, ...] = Field(min_length=1, max_length=3)
    # The decided clockwise correction; None when no direction wins clearly.
    orientation_degrees: Literal[0, 90, 180, 270] | None = None


# The projection profile looks for the skew within this many degrees.
PROFILE_LIMIT = 12.0


class SkewComparison(Record):
    """Two independent measurements of the page skew, as clockwise corrections (#88)."""

    rule: Literal["skew-comparison/1"] = "skew-comparison/1"
    # Tesseract's layout analysis; None when it found no text lines.
    layout_degrees: Annotated[float, Field(ge=-45, le=45)] | None
    # The angle at which the ink falls into the sharpest pixel rows.
    profile_degrees: float = Field(ge=-PROFILE_LIMIT, le=PROFILE_LIMIT)
    # Its row contrast as a multiple of the usual one, 0 on a page without ink.
    distinctness: float = Field(ge=0, allow_inf_nan=False)
    # The strongest other direction, as a share of the best one.
    rival: float = Field(ge=0, le=1)


class Observation(Record):
    schema_version: Literal["observation/1"] = "observation/1"
    kind: Literal[
        "code", "zone_text", "ocr_text", "orientation", "skew", "registration", "text_source"
    ]
    source_page_id: str  # page instance: plan/1-2 SourcePage ID or plan/3 input-<k>:page:<n>
    source_sha256: Sha256  # the input bytes the page belongs to
    engine: Engine
    profile: ProfileRef | None = None
    coordinate_basis: Literal["page-points/1"] = "page-points/1"
    raster: RasterGeometry | None = None  # set when the observation came from a raster
    location: tuple[Point, ...] | None = None  # polygon in page points, clockwise
    value: Text | None = None
    symbology: Name | None = None  # for codes, e.g. "QRCode", "DataMatrix", "Code128"
    skew_degrees: Annotated[float, Field(ge=-45, le=45)] | None = None
    orientation_degrees: Literal[0, 90, 180, 270] | None = None
    # Raw OSD margin, not a probability and not the OCR confidence field.
    orientation_confidence: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    # Only when the profile asks for it and the OSD result is uncertain; the OSD fields above
    # keep their raw values. Omitted when absent, so older artifacts keep their bytes.
    orientation_comparison: OrientationComparison | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # The measurements behind the skew; absent in artifacts from before #88, which stay valid.
    skew_comparison: SkewComparison | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    confidence: Annotated[float, Field(ge=0, le=1)] | None = None
    review: tuple[Annotated[str, StringConstraints(max_length=256)], ...] = ()
    text_source: TextSource | None = None

    @model_validator(mode="after")
    def _source_kind(self) -> "Observation":
        if (self.kind == "text_source") != (self.text_source is not None):
            raise ValueError("Only text_source observations require text_source fields.")
        if self.kind != "orientation" and (
            self.orientation_degrees is not None
            or self.orientation_confidence is not None
            or self.orientation_comparison is not None
        ):
            raise ValueError("Only orientation observations may have OSD fields.")
        if self.kind != "skew" and self.skew_comparison is not None:
            raise ValueError("Only skew observations may have a skew comparison.")
        if (
            self.kind == "orientation"
            and (self.orientation_degrees is None or self.orientation_confidence is None)
            and (
                self.orientation_comparison is None
                or self.orientation_comparison.orientation_degrees is None
            )
            and not self.review
        ):
            raise ValueError("Unknown orientation requires review.")
        return self


class ObservationSet(Record):
    """All observations of one recognition step for one input, stored as one artifact."""

    schema_version: Literal["observation-set/1"] = "observation-set/1"
    operation: Name
    source_sha256: Sha256
    profile: ProfileRef | None = None
    profile_sha256: Sha256 | None = None
    # 1-based pages that were examined; a page without observations was still looked at.
    pages: tuple[Annotated[int, Field(gt=0)], ...] = ()
    observations: tuple[Observation, ...]
