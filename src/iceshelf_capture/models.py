"""Versioned interchange models for the first single-PDF processing slice."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class SourceDocument(Record):
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: int = Field(gt=0)
    page_count: int = Field(gt=0)


class SourcePage(Record):
    page_id: str
    page_number: int = Field(gt=0)
    media_box: tuple[float, float, float, float]
    rotation_clockwise: Literal[0, 90, 180, 270]


class Inventory(Record):
    schema_version: Literal["inventory/1"] = "inventory/1"
    source: SourceDocument
    pages: tuple[SourcePage, ...]


class RotatePage(Record):
    operation: Literal["rotate_page"] = "rotate_page"
    source_page_id: str
    delta_clockwise: Literal[90, 180, 270]


class PageMapping(Record):
    occurrence_id: str
    output_page_number: int = Field(gt=0)
    source_page_id: str


class Plan(Record):
    schema_version: Literal["plan/1"] = "plan/1"
    source: SourceDocument
    operations: tuple[RotatePage, ...] = Field(min_length=1)
    output_mapping: tuple[PageMapping, ...] = Field(min_length=1)
    plan_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


ExclusionReason = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)
]


class ExcludePage(Record):
    operation: Literal["exclude_page"] = "exclude_page"
    source_page_id: str
    reason: ExclusionReason


class PlanV2(Record):
    schema_version: Literal["plan/2"] = "plan/2"
    source: SourceDocument
    output_mapping: tuple[PageMapping, ...] = Field(min_length=1)
    exclusions: tuple[ExcludePage, ...]
    rotations: tuple[RotatePage, ...]
    plan_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


ProcessingPlan = Plan | PlanV2
plan_adapter = TypeAdapter(Annotated[ProcessingPlan, Field(discriminator="schema_version")])


class AppliedPage(Record):
    occurrence_id: str
    output_page_number: int
    source_page_id: str
    rotation_before_clockwise: Literal[0, 90, 180, 270]
    delta_clockwise: Literal[0, 90, 180, 270]
    rotation_after_clockwise: Literal[0, 90, 180, 270]


class Manifest(Record):
    schema_version: Literal["manifest/1"] = "manifest/1"
    plan_digest: str
    source: SourceDocument
    output_file: Literal["result.pdf"] = "result.pdf"
    output_sha256: str
    engine_versions: dict[str, str]
    pages: tuple[AppliedPage, ...]


class ExcludedPage(Record):
    source_page_id: str
    source_page_number: int = Field(gt=0)
    reason: ExclusionReason


class ManifestV2(Record):
    schema_version: Literal["manifest/2"] = "manifest/2"
    plan_digest: str
    source: SourceDocument
    output_file: Literal["result.pdf"] = "result.pdf"
    output_sha256: str
    engine_versions: dict[str, str]
    pages: tuple[AppliedPage, ...]
    excluded: tuple[ExcludedPage, ...]
