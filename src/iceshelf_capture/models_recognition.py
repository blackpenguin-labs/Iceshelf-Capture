"""Versioned recognition profiles (recognition-profile/1) for codes (#8) and zones (#9).

A profile is the owner-approved policy input of recognition: which symbologies to read, which
payloads mark separator sheets, and which zone template applies. Observations and proposals
cite the profile by name, revision, and SHA-256, so every proposal is traceable to the exact
rules that produced it. Template coordinates use ``page-points/1`` (see ``geometry``).
"""

from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, StringConstraints, ValidationError, model_validator

from iceshelf_capture.control_files import read_control_file
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.geometry import Point
from iceshelf_capture.models import Record
from iceshelf_capture.publication import canonical_json, sha256

MAX_PROFILE_BYTES = 1024 * 1024
Name = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/+-]{0,127}$")]
Payload = Annotated[str, StringConstraints(min_length=1, max_length=256)]
TemplateBox = tuple[float, float, float, float]  # page-points/1: x0, y0 (top), x1, y1 (bottom)
Symbology = Literal["QRCode", "DataMatrix", "Code128", "EAN13", "Code39", "PDF417", "Aztec"]


class CodeRules(Record):
    """Decode enabled codes; only separator formats can mark or resemble separator sheets."""

    symbologies: tuple[Symbology, ...] = Field(min_length=1, max_length=8)
    # Exact payloads that mark a separator sheet; matching pages become exclusion proposals.
    separator_values: tuple[Payload, ...] = Field(default=(), max_length=16)
    # Empty means all enabled symbologies, for matching and damaged-separator review.
    separator_symbologies: tuple[Symbology, ...] = ()

    @model_validator(mode="after")
    def _separator_subset(self) -> "CodeRules":
        if not set(self.separator_symbologies) <= set(self.symbologies):
            raise ValueError("Separator symbologies must be a subset of enabled symbologies.")
        return self


class AnchorSpec(Record):
    name: Name
    # "mark": a solid dark square; "text": an exact string in the page's text layer.
    kind: Literal["mark", "text"]
    position: Point  # expected center in template space
    text: Payload | None = None
    # Side length of a "mark" anchor's square, in points; None means the 6 mm default.
    mark_size: float | None = Field(default=None, gt=0, le=144)
    search_radius: float = Field(default=36.0, gt=0, le=144)

    @model_validator(mode="after")
    def _text_matches_kind(self) -> "AnchorSpec":
        if (self.kind == "text") != (self.text is not None):
            raise ValueError("Text anchors need text; mark anchors must not have it.")
        if self.kind == "text" and self.mark_size is not None:
            raise ValueError("Only mark anchors have a mark size.")
        return self


class ZoneSpec(Record):
    name: Name
    box: TemplateBox
    source: Literal["text_layer", "ocr"] = "text_layer"


class ZoneTemplate(Record):
    page_size: Point
    anchors: tuple[AnchorSpec, ...] = Field(min_length=2, max_length=8)
    zones: tuple[ZoneSpec, ...] = Field(min_length=1, max_length=64)
    # Largest accepted anchor residual after registration, in points.
    max_residual: float = Field(default=4.0, gt=0, le=36)
    # 1-based page numbers the template applies to; None means every page.
    pages: tuple[Annotated[int, Field(gt=0)], ...] | None = None


Language = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{1,31}$")]


class OCRRules(Record):
    languages: tuple[Language, ...] = Field(min_length=1, max_length=4)
    pages: Literal["scanned", "scanned_and_hybrid", "all"] = "scanned"
    min_confidence: float = Field(default=0.6, ge=0, le=1)

    @model_validator(mode="after")
    def _unique(self) -> "OCRRules":
        if len(set(self.languages)) != len(self.languages):
            raise ValueError("OCR languages must be unique.")
        return self


class OrientationComparisonRules(Record):
    """Limits of the OCR comparison for a page whose OSD result is uncertain (#85)."""

    # Letters and digits the winning direction needs.
    min_characters: int = Field(default=20, ge=1, le=65536)
    # Mean OCR confidence of the winning direction and its distance to the opposite one.
    min_confidence: float = Field(default=0.6, ge=0, le=1)
    min_difference: float = Field(default=0.3, gt=0, le=1)


class GeometryRules(Record):
    orientation: bool = True
    skew: bool = True
    min_orientation_confidence: float = Field(default=10.0, ge=0, allow_inf_nan=False)
    max_skew_degrees: float = Field(default=5.0, gt=0, le=45, allow_inf_nan=False)
    # Off by default and omitted when absent, so profiles without it keep their digest.
    ocr_comparison: OrientationComparisonRules | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _comparison_needs_orientation(self) -> "GeometryRules":
        if self.ocr_comparison is not None and not self.orientation:
            raise ValueError("The OCR comparison requires orientation detection.")
        return self


class RecognitionProfile(Record):
    schema_version: Literal["recognition-profile/1"] = "recognition-profile/1"
    name: Name
    revision: int = Field(ge=1)
    dpi: float = Field(default=200.0, gt=0, le=300)
    codes: CodeRules | None = None
    zones: ZoneTemplate | None = None
    ocr: OCRRules | None = None
    # Added after profiles were already embedded in plans: an absent section is omitted
    # from the canonical form, so earlier profile and text-layer plan digests stay valid.
    geometry: GeometryRules | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def _has_work(self) -> "RecognitionProfile":
        if (
            self.codes is None
            and self.zones is None
            and self.ocr is None
            and not (self.geometry and (self.geometry.orientation or self.geometry.skew))
        ):
            raise ValueError("A recognition profile needs codes, zones, OCR, or geometry.")
        if self.zones and any(zone.source == "ocr" for zone in self.zones.zones) and not self.ocr:
            raise ValueError("OCR zones require OCR rules.")
        if self.geometry and self.geometry.ocr_comparison and not self.ocr:
            raise ValueError("The OCR comparison requires OCR rules.")
        return self


def profile_digest(profile: RecognitionProfile) -> str:
    return sha256(canonical_json(profile.model_dump(mode="json")))


def load_profile(path: Path) -> RecognitionProfile:
    """Read at most 1 MiB of recognition-profile/1 JSON and validate its strict schema."""
    data = read_control_file(path, MAX_PROFILE_BYTES)
    if len(data) > MAX_PROFILE_BYTES:
        raise CaptureError(
            "Recognition profile exceeds 1048576 bytes (1 MiB maximum).", code="SCHEMA_INVALID"
        )
    try:
        return RecognitionProfile.model_validate_json(data)
    except ValidationError:
        raise CaptureError(
            "Invalid recognition profile (schema recognition-profile/1).", code="SCHEMA_INVALID"
        ) from None
