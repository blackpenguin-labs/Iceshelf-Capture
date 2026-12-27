"""Separate, hash-bound searchable derivative contracts; no native imports."""

from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from iceshelf_capture.geometry import Box, Point
from iceshelf_capture.models import Record
from iceshelf_capture.models_batch import (
    CompletedOutput,
    DeskewRecord,
    Rotation,
    Sha256,
)
from iceshelf_capture.models_observation import ProfileRef
from iceshelf_capture.models_recognition import RecognitionProfile

FileName = Annotated[str, StringConstraints(pattern=r"^result-[1-9][0-9]*\.pdf$")]


class RunBinding(Record):
    manifest_sha256: Sha256
    receipt_sha256: Sha256
    outputs: tuple[CompletedOutput, ...]


class ObservationBindingV1(Record):
    sha256: Sha256
    source_sha256: Sha256
    profile: ProfileRef
    profile_sha256: Sha256


class ObservationBinding(ObservationBindingV1):
    profile_content: RecognitionProfile


class TextLine(Record):
    text: str = Field(min_length=1, max_length=4096)
    polygon: tuple[Point, Point, Point, Point]


class LayerPageV1(Record):
    page_number: int = Field(gt=0)
    source_page_id: str
    is_copy: bool
    media_box: Box
    rotation_clockwise: Rotation
    source_digest: Sha256
    decision: Literal["add", "skip"]
    reason: Literal["ocr", "native", "hybrid", "incomplete", "not_required", "no_observation"]
    lines: tuple[TextLine, ...] = Field(max_length=256)
    stream_sha256: Sha256 | None
    line_count: int = Field(ge=0, le=256)


class LayerPage(LayerPageV1):
    reason: Literal[
        "ocr",
        "native",
        "hybrid",
        "incomplete",
        "not_required",
        "no_observation",
        "low_confidence",
        "no_text",
        "unbalanced_graphics_state",
        "unverifiable_text",
        "reserved_font_resource",
    ]
    ocr_confidence: float | None = Field(ge=0, le=1)
    min_confidence: float | None = Field(ge=0, le=1)
    # Written only for a page whose OCR output hit its bound, so every other plan and
    # manifest keeps its bytes and digest.
    ocr_truncated: Literal[True] | None = Field(default=None, exclude_if=lambda v: v is None)


class LayerPageV4(LayerPage):
    """textlayer-plan/4 page: the composition deskew applied to this page (None = none).

    Planning maps the OCR quads through this matrix before writing and placement
    verification. textlayer-plan/2 and /3 stay byte-identical to their pre-deskew
    serialization, so their digests keep validating historical artifacts.
    """

    deskew: DeskewRecord | None = None


class LayerOutputV1(Record):
    source_file: FileName
    source_sha256: Sha256
    derivative_file: (
        Annotated[str, StringConstraints(pattern=r"^searchable-[1-9][0-9]*\.pdf$")] | None
    )
    pages: tuple[LayerPageV1, ...] = Field(min_length=1, max_length=5000)


class LayerOutput(LayerOutputV1):
    pages: tuple[LayerPage, ...] = Field(min_length=1, max_length=5000)


class LayerOutputV4(LayerOutputV1):
    pages: tuple[LayerPageV4, ...] = Field(min_length=1, max_length=5000)


class TextLayerPlanV1(Record):
    schema_version: Literal["textlayer-plan/1"] = "textlayer-plan/1"
    run: RunBinding
    observations: tuple[ObservationBindingV1, ...]
    font_sha256: Sha256
    outputs: tuple[LayerOutputV1, ...] = Field(min_length=1, max_length=100)
    plan_digest: Sha256


class TextLayerPlanV2(TextLayerPlanV1):
    schema_version: Literal["textlayer-plan/2"] = "textlayer-plan/2"
    observations: tuple[ObservationBinding, ...]
    outputs: tuple[LayerOutput, ...] = Field(min_length=1, max_length=100)


class TextLayerPlan(TextLayerPlanV2):
    schema_version: Literal["textlayer-plan/3"] = "textlayer-plan/3"


class TextLayerPlanV4(TextLayerPlan):
    """textlayer-plan/4: textlayer-plan/3 plus per-page deskew provenance."""

    schema_version: Literal["textlayer-plan/4"] = "textlayer-plan/4"
    outputs: tuple[LayerOutputV4, ...] = Field(min_length=1, max_length=100)


class LayerResultV1(Record):
    output: LayerOutputV1
    sha256: Sha256 | None


class LayerResult(LayerResultV1):
    output: LayerOutput


class LayerResultV4(LayerResultV1):
    output: LayerOutputV4


class TextLayerManifestV1(Record):
    schema_version: Literal["textlayer-manifest/1"] = "textlayer-manifest/1"
    plan_digest: Sha256
    run: RunBinding
    observations: tuple[ObservationBindingV1, ...]
    font_sha256: Sha256
    outputs: tuple[LayerResultV1, ...]
    engine_versions: dict[str, str]


class TextLayerManifestV2(TextLayerManifestV1):
    schema_version: Literal["textlayer-manifest/2"] = "textlayer-manifest/2"
    observations: tuple[ObservationBinding, ...]
    outputs: tuple[LayerResult, ...]


class TextLayerManifest(TextLayerManifestV2):
    schema_version: Literal["textlayer-manifest/3"] = "textlayer-manifest/3"


class TextLayerManifestV4(TextLayerManifest):
    """textlayer-manifest/4: textlayer-manifest/3 plus per-page deskew provenance."""

    schema_version: Literal["textlayer-manifest/4"] = "textlayer-manifest/4"
    outputs: tuple[LayerResultV4, ...]


class TextLayerCompletion(Record):
    schema_version: Literal["textlayer-completion/1"] = "textlayer-completion/1"
    plan_digest: Sha256
    manifest_sha256: Sha256
    outputs: tuple[CompletedOutput, ...]
