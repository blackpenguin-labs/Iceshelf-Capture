"""Versioned contracts for multi-input Split/Merge: layout/1-2, plan/3-6, and manifest/3-6."""

import math
from typing import Annotated, Literal

from pydantic import Field, StringConstraints, model_validator

from iceshelf_capture import deskew
from iceshelf_capture.models import ExclusionReason, Record, SourceDocument

InputId = Annotated[str, StringConstraints(pattern=r"^input-[1-9][0-9]*$")]
OutputId = Annotated[str, StringConstraints(pattern=r"^output-[1-9][0-9]*$")]
# Page instance: one page of one input instance, independent of the bytes' hash.
PageInstanceId = Annotated[str, StringConstraints(pattern=r"^input-[1-9][0-9]*:page:[1-9][0-9]*$")]
OccurrenceId = Annotated[str, StringConstraints(pattern=r"^output-[1-9][0-9]*:page:[1-9][0-9]*$")]
Sha256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
V5_MIN_FIT_SCALE = 0.98
Rotation = Literal[0, 90, 180, 270]

# Human page reference in a layout: "INPUT:PAGE", optional "@DEGREES", optional "+copy".
LayoutPageRef = Annotated[
    str, StringConstraints(pattern=r"^[1-9][0-9]{0,3}:[1-9][0-9]{0,3}(@(90|180|270))?(\+copy)?$")
]
# layout/2 adds the optional deskew suffix "~DEG" (signed, at most two decimals) between
# the rotation and "+copy", for example "1:3@180~-1.25+copy".
LayoutPageRefV2 = Annotated[
    str,
    StringConstraints(
        pattern=r"^[1-9][0-9]{0,3}:[1-9][0-9]{0,3}(@(90|180|270))?(~-?[0-9]{1,2}(\.[0-9]{1,2})?)?(\+copy)?$"
    ),
]


class LayoutOutput(Record):
    pages: tuple[LayoutPageRef, ...] = Field(min_length=1)


class LayoutExclusion(Record):
    page: Annotated[str, StringConstraints(pattern=r"^[1-9][0-9]{0,3}:[1-9][0-9]{0,3}$")]
    reason: ExclusionReason


class Layout(Record):
    """Human-authored composition request; translated into a hash-bound plan/3."""

    schema_version: Literal["layout/1"]
    outputs: tuple[LayoutOutput, ...] = Field(min_length=1)
    exclusions: tuple[LayoutExclusion, ...] = ()


class LayoutOutputV2(Record):
    pages: tuple[LayoutPageRefV2, ...] = Field(min_length=1)


class LayoutV2(Layout):
    """layout/2: layout/1 plus optional per-reference deskew angles."""

    schema_version: Literal["layout/2"]
    outputs: tuple[LayoutOutputV2, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _bounded_degrees(self) -> "LayoutV2":
        for reference in (page for output in self.outputs for page in output.pages):
            _, separator, degrees = reference.removesuffix("+copy").partition("~")
            if not separator:
                continue
            value = float(degrees)
            if not (math.isfinite(value) and 0 < abs(value) <= 10 and value == round(value, 2)):
                raise ValueError(f"Invalid deskew angle in page reference {reference!r}.")
        return self


class InputDocument(Record):
    input_id: InputId
    source: SourceDocument


class Occurrence(Record):
    occurrence_id: OccurrenceId
    output_page_number: int = Field(gt=0)
    source_page_id: PageInstanceId
    delta_clockwise: Rotation = 0
    # Every use of a page instance after its first one must be declared as a copy.
    is_copy: bool = False


class OutputDocument(Record):
    output_id: OutputId
    file_name: Annotated[str, StringConstraints(pattern=r"^result-[1-9][0-9]*\.pdf$")]
    pages: tuple[Occurrence, ...] = Field(min_length=1)


class ExcludeInstance(Record):
    operation: Literal["exclude_page"] = "exclude_page"
    source_page_id: PageInstanceId
    reason: ExclusionReason


class PlanV3(Record):
    schema_version: Literal["plan/3"] = "plan/3"
    inputs: tuple[InputDocument, ...] = Field(min_length=1)
    outputs: tuple[OutputDocument, ...] = Field(min_length=1)
    exclusions: tuple[ExcludeInstance, ...]
    plan_digest: Sha256


class OccurrenceV4(Occurrence):
    """plan/4 occurrence: 0 means no deskew; otherwise signed display-clockwise degrees."""

    deskew_degrees: float = 0.0

    @model_validator(mode="after")
    def _bounded_deskew(self) -> "OccurrenceV4":
        value = self.deskew_degrees
        if not (
            math.isfinite(value)
            and (
                value == 0
                or (0 < abs(value) <= 10 and round(value, 2) == value and abs(value) >= 0.01)
            )
        ):
            raise ValueError("deskew_degrees must be 0 or a nonzero angle within ±10 degrees.")
        return self


class OutputDocumentV4(OutputDocument):
    pages: tuple[OccurrenceV4, ...] = Field(min_length=1)


class PlanV4(PlanV3):
    """plan/4: plan/3 plus per-occurrence deskew degrees (0 = none)."""

    schema_version: Literal["plan/4"] = "plan/4"
    outputs: tuple[OutputDocumentV4, ...] = Field(min_length=1)


class OccurrenceV6(OccurrenceV4):
    """plan/6 occurrence: plan/4 plus the fit scale (1 = pure rotation, no scaling)."""

    deskew_scale: float = 1.0

    @model_validator(mode="after")
    def _bounded_scale(self) -> "OccurrenceV6":
        if not deskew.valid_scale(self.deskew_scale):
            raise ValueError("deskew_scale must lie within [0.90, 1] at four decimals.")
        if self.deskew_scale != 1.0 and not self.deskew_degrees:
            raise ValueError("deskew_scale below 1 requires a nonzero deskew_degrees.")
        return self


class OccurrenceV5(OccurrenceV6):
    """The original fitted schema retains its narrower scale bound."""

    deskew_scale: float = Field(default=1.0, ge=V5_MIN_FIT_SCALE)


class OutputDocumentV6(OutputDocumentV4):
    pages: tuple[OccurrenceV6, ...] = Field(min_length=1)


class OutputDocumentV5(OutputDocumentV4):
    pages: tuple[OccurrenceV5, ...] = Field(min_length=1)


class PlanV5(PlanV4):
    """plan/5: plan/4 plus the per-occurrence deskew fit scale (#71)."""

    schema_version: Literal["plan/5"] = "plan/5"
    outputs: tuple[OutputDocumentV5, ...] = Field(min_length=1)


class PlanV6(PlanV4):
    """plan/6 permits fitted occurrences below the plan/5 floor."""

    schema_version: Literal["plan/6"] = "plan/6"
    outputs: tuple[OutputDocumentV6, ...] = Field(min_length=1)


BatchPlan = PlanV3 | PlanV4 | PlanV5 | PlanV6


class AppliedOccurrence(Record):
    occurrence_id: OccurrenceId
    output_page_number: int = Field(gt=0)
    source_page_id: PageInstanceId
    input_id: InputId
    source_page_number: int = Field(gt=0)
    rotation_before_clockwise: Rotation
    delta_clockwise: Rotation
    rotation_after_clockwise: Rotation
    is_copy: bool


class OutputResult(Record):
    output_id: OutputId
    file_name: str
    sha256: Sha256
    page_count: int = Field(gt=0)
    pages: tuple[AppliedOccurrence, ...]


class ExcludedInstance(Record):
    source_page_id: PageInstanceId
    input_id: InputId
    source_page_number: int = Field(gt=0)
    reason: ExclusionReason


class DeskewRecord(Record):
    """Per-occurrence deskew provenance in manifest/4: angle, matrix, and P/S hashes."""

    degrees: float
    matrix: tuple[float, float, float, float, float, float]
    prefix_sha256: Sha256
    suffix_sha256: Sha256

    @model_validator(mode="after")
    def _finite(self) -> "DeskewRecord":
        if not all(math.isfinite(value) for value in (self.degrees, *self.matrix)):
            raise ValueError("Deskew geometry must be finite.")
        return self


class DeskewRecordV6(DeskewRecord):
    """Deskew provenance in manifest/6: manifest/4's record plus the fit scale."""

    scale: float

    @model_validator(mode="after")
    def _bounded_scale(self) -> "DeskewRecordV6":
        if not deskew.valid_scale(self.scale):
            raise ValueError("Deskew scale must lie within [0.90, 1] at four decimals.")
        if self.scale < 1 and not self.degrees:
            raise ValueError("Deskew scale below 1 requires a nonzero angle.")
        return self


class DeskewRecordV5(DeskewRecordV6):
    scale: float = Field(ge=V5_MIN_FIT_SCALE)


class ManifestV3(Record):
    schema_version: Literal["manifest/3"] = "manifest/3"
    plan_digest: Sha256
    inputs: tuple[InputDocument, ...]
    outputs: tuple[OutputResult, ...]
    excluded: tuple[ExcludedInstance, ...]
    engine_versions: dict[str, str]


class CompletedOutput(Record):
    file_name: str
    sha256: Sha256


class AppliedDeskewOccurrence(AppliedOccurrence):
    """manifest/4 occurrence: the applied page plus its deskew provenance (None = none)."""

    deskew: DeskewRecord | None = None


class OutputResultV4(OutputResult):
    pages: tuple[AppliedDeskewOccurrence, ...] = Field(min_length=1)


class AppliedDeskewOccurrenceV5(AppliedDeskewOccurrence):
    """manifest/5 occurrence: the deskew record carries the fit scale."""

    deskew: DeskewRecordV5 | None = None


class OutputResultV5(OutputResultV4):
    pages: tuple[AppliedDeskewOccurrenceV5, ...] = Field(min_length=1)


class AppliedDeskewOccurrenceV6(AppliedDeskewOccurrence):
    deskew: DeskewRecordV6 | None = None


class OutputResultV6(OutputResultV4):
    pages: tuple[AppliedDeskewOccurrenceV6, ...] = Field(min_length=1)


class ManifestV4(ManifestV3):
    """manifest/4: manifest/3 plus per-occurrence angle, matrix, and P/S SHA-256."""

    schema_version: Literal["manifest/4"] = "manifest/4"
    outputs: tuple[OutputResultV4, ...] = Field(min_length=1)


class ManifestV5(ManifestV4):
    """manifest/5: manifest/4 plus the fit scale in every deskew record."""

    schema_version: Literal["manifest/5"] = "manifest/5"
    outputs: tuple[OutputResultV5, ...] = Field(min_length=1)


class ManifestV6(ManifestV4):
    """manifest/6 records the plan/6 fit scale in every deskew record."""

    schema_version: Literal["manifest/6"] = "manifest/6"
    outputs: tuple[OutputResultV6, ...] = Field(min_length=1)


BatchManifest = ManifestV3 | ManifestV4 | ManifestV5 | ManifestV6


class CompletionV2(Record):
    """Group receipt: written last, only after every output is published and verified."""

    schema_version: Literal["completion/2"] = "completion/2"
    plan_digest: Sha256
    manifest_sha256: Sha256
    outputs: tuple[CompletedOutput, ...] = Field(min_length=1)
