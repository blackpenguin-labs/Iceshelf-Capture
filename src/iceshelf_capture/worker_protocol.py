"""Strict, bounded worker/1 wire contracts; no native imports."""

import math
from typing import Annotated, Literal

from pydantic import Field, TypeAdapter, model_validator

from iceshelf_capture import deskew
from iceshelf_capture.batch_planning import MAX_INPUTS, MAX_OUTPUTS
from iceshelf_capture.errors import IsolationCode, OutputCheck, WorkerFailureKind
from iceshelf_capture.geometry import RasterGeometry
from iceshelf_capture.limits import DEFAULT_LIMITS, MAX_DPI, IsolationMode, WorkerLimits
from iceshelf_capture.models import Inventory, ProcessingPlan, Record
from iceshelf_capture.models_annotation import PageAnnotationReferences
from iceshelf_capture.models_batch import (
    BatchPlan,
    DeskewRecord,
    DeskewRecordV5,
    DeskewRecordV6,
    PlanV4,
)
from iceshelf_capture.models_blank import InkSet
from iceshelf_capture.models_features import DocumentFeaturesV4, FeatureRemoval
from iceshelf_capture.models_form import FormEvidence, form_digest
from iceshelf_capture.models_observation import Engine, ObservationSet
from iceshelf_capture.models_optional_content import OptionalContent, optional_digest
from iceshelf_capture.models_outline import Outline
from iceshelf_capture.models_readiness import MAX_OCR_LANGUAGES, ReadinessProbe
from iceshelf_capture.models_recognition import Language, RecognitionProfile
from iceshelf_capture.models_textlayer import LayerOutput, LayerOutputV4
from iceshelf_capture.models_worker_features import PageGeometry, PageLinks
from iceshelf_capture.ocr_data import HOST_CONDITIONS

# Only these application-owned, fixed messages may cross the process boundary.
Detail = Literal[
    "Input must contain 1–134217728 bytes (128 MiB maximum).",
    "Encrypted PDFs are not supported in this slice.",
    "Invalid PDF page rotation: expected a multiple of 90.",
    "PDF page tree exceeds the supported inheritance depth.",
    "PDF must contain between 1 and 1000 pages.",
    "Requested OCR language data is missing.",
    "OCR engine initialization failed.",
    "OCR recognition failed.",
    "Glyphless font is missing or invalid.",
    "Reserved text-layer font resource already exists.",
]
TestOperation = Literal[
    "sleep",
    "allocate",
    "crash",
    "flood_stdout",
    "flood_stderr",
    "write_big",
    "bad_response",
    "exit_after_ok",
    "cpu",
    "internal_error",
    "os_error",
]


MAX_PNG_BYTES = 6 * 1024 * 1024
# Leave space for geometry and the worker envelope below the 8 MiB response cap.
MAX_PNG_BASE64 = 8 * 1024 * 1024 - 16 * 1024


class PageImageRequest(Record):
    page_number: int = Field(ge=1)
    dpi: float = Field(gt=0, le=MAX_DPI)
    longest_edge: int = Field(ge=256, le=4096)
    color: bool = False


class WorkerRequest(Record):
    schema_version: Literal["worker/1"] = "worker/1"
    operation: Literal[
        "inventory",
        "transform",
        "transform_batch",
        "verify",
        "verify_batch",
        "recognize",
        "render_page_image",
        "ocr_info",
        "textlayer_font",
        "textlayer_state",
        "textlayer_text",
        "textlayer_transform",
        "textlayer_verify",
        "deskew_check",
        "deskew_verify",
        "deskew_provenance",
        "page_ink",
        "readiness",
    ]
    mode: IsolationMode = "strict"
    limits: WorkerLimits = DEFAULT_LIMITS
    input_path: str
    output_path: str | None = None
    plan: ProcessingPlan | None = None
    expected_inventory: Inventory | None = None
    batch_plan: BatchPlan | None = None
    # The field cap is the deskew_verify combined maximum: every composition source
    # plus every derivative output in one request. Each operation bounds its own
    # count (batch transform/deskew check: the plan inputs; deskew verification:
    # inputs + outputs; batch verification: at most 100).
    input_paths: tuple[str, ...] = Field(default=(), max_length=MAX_INPUTS + MAX_OUTPUTS)
    output_paths: tuple[str, ...] = Field(default=(), max_length=5000)
    expected_inventories: tuple[Inventory, ...] = Field(default=(), max_length=32)
    page_image: PageImageRequest | None = None
    profile: RecognitionProfile | None = None
    # 1-based pages for one recognition job; the parent splits large inputs into jobs.
    pages: tuple[Annotated[int, Field(gt=0, le=1000)], ...] = Field(default=(), max_length=1000)
    # recognize only: decide uncertain orientations by OCR. The parent leaves it out when a
    # page did not finish within the worker limits (#85).
    compare_orientation: bool = False
    # textlayer-plan/4 outputs carry per-page deskew provenance; /1-/3 outputs do not.
    layer_output: LayerOutput | LayerOutputV4 | None = None
    font_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None = None
    # Keep both fitted record types explicit so serialization preserves scale for
    # either schema. The worker checks these records against run pages in plan order.
    deskew_records: tuple[DeskewRecordV5 | DeskewRecordV6 | DeskewRecord, ...] = Field(
        default=(), max_length=5000
    )
    # deskew_check only: compute the fit scale of each deskewed occurrence (compose) instead
    # of validating the scale the plan binds (Apply).
    fit_scale: bool = False
    min_fit_scale: float = deskew.DEFAULT_MIN_FIT_SCALE
    # readiness only: the OCR languages whose data and Tesseract initialization are checked.
    ocr_languages: tuple[Language, ...] = Field(default=(), max_length=MAX_OCR_LANGUAGES)
    test_operation: TestOperation | None = None

    @model_validator(mode="after")
    def valid_request(self) -> "WorkerRequest":
        if self.operation == "render_page_image":
            if self.page_image is None:
                raise ValueError("Page image rendering requires parameters.")
        elif self.page_image is not None:
            raise ValueError("Unexpected page image parameters.")
        if self.operation in ("textlayer_text", "textlayer_transform", "textlayer_verify"):
            if self.layer_output is None or self.font_sha256 is None:
                raise ValueError("Text layer requires its output plan and font hash.")
            if self.operation == "textlayer_transform":
                if self.output_path is None or self.input_paths:
                    raise ValueError("Text layer transformation requires one output.")
            elif self.operation == "textlayer_verify" and (
                len(self.input_paths) != 2 or self.input_path != self.input_paths[0]
            ):
                raise ValueError("Text layer verification requires source and derivative.")
        elif self.layer_output is not None or self.font_sha256 is not None:
            raise ValueError("Unexpected text layer fields.")
        if self.operation == "transform" and (
            self.output_path is None or self.plan is None or self.expected_inventory is None
        ):
            raise ValueError("Transform requires output, plan, and inventory.")
        if self.operation != "transform" and (
            self.plan is not None
            or self.expected_inventory is not None
            or (self.output_path is not None and self.operation != "textlayer_transform")
        ):
            raise ValueError("Unexpected transform fields.")
        if self.operation == "transform_batch":
            if (
                self.batch_plan is None
                or not self.input_paths
                or len(self.input_paths) != len(self.batch_plan.inputs)
                or len(self.expected_inventories) != len(self.input_paths)
                or len(self.output_paths) != len(self.batch_plan.outputs)
                or len(set(self.output_paths)) != len(self.output_paths)
                or set(self.input_paths) & set(self.output_paths)
                or self.input_path != self.input_paths[0]
            ):
                raise ValueError("Batch transform requires matching paths, plan, and inventories.")
        elif self.operation == "deskew_check":
            if (
                self.batch_plan is None
                or not self.input_paths
                or len(self.input_paths) != len(self.batch_plan.inputs)
                or len(self.expected_inventories) != len(self.input_paths)
                or self.output_paths
                or self.input_path != self.input_paths[0]
            ):
                raise ValueError("Deskew check requires matching sources, plan, and inventories.")
        elif self.operation == "deskew_verify":
            if (
                self.batch_plan is None
                or not self.input_paths
                or len(self.input_paths)
                != len(self.batch_plan.inputs) + len(self.batch_plan.outputs)
                or self.input_path != self.input_paths[0]
                or self.expected_inventories
            ):
                raise ValueError("Deskew verification requires ordered sources and derivatives.")
        elif self.operation == "deskew_provenance":
            if (
                not isinstance(self.batch_plan, PlanV4)
                or not self.input_paths
                or len(self.input_paths) != len(self.batch_plan.outputs)
                or self.input_path != self.input_paths[0]
                or self.output_paths
                or self.expected_inventories
                or not self.deskew_records
                or len(self.deskew_records)
                != sum(
                    1
                    for output in self.batch_plan.outputs
                    for occurrence in output.pages
                    if occurrence.deskew_degrees
                )
            ):
                raise ValueError(
                    "Deskew provenance requires the plan, ordered run outputs, and records."
                )
        elif self.operation in ("verify_batch", "textlayer_verify"):
            if (
                not 1 <= len(self.input_paths) <= 100
                or self.input_path != self.input_paths[0]
                or self.batch_plan is not None
                or self.output_paths
                or self.expected_inventories
            ):
                raise ValueError("Batch verification requires only ordered input paths.")
        elif self.batch_plan is not None or any(
            (self.input_paths, self.output_paths, self.expected_inventories)
        ):
            raise ValueError("Unexpected batch transform fields.")
        if self.operation != "deskew_provenance" and self.deskew_records:
            raise ValueError("Unexpected deskew records.")
        if not deskew.valid_scale(self.min_fit_scale) or (
            not self.fit_scale and self.min_fit_scale != deskew.DEFAULT_MIN_FIT_SCALE
        ):
            raise ValueError("Invalid deskew fit floor.")
        if self.fit_scale and (
            self.operation != "deskew_check"
            or any(
                getattr(occurrence, "deskew_scale", 1.0) != 1.0
                for output in self.batch_plan.outputs
                for occurrence in output.pages
            )
        ):
            raise ValueError("Fitting is only requested for a deskew check of an unscaled plan.")
        if self.operation == "recognize":
            if (
                self.profile is None
                or not self.pages
                or list(self.pages) != sorted(set(self.pages))
            ):
                raise ValueError("Recognition requires a profile and ascending unique pages.")
        elif self.operation == "ocr_info":
            if self.profile is None or self.profile.ocr is None or self.pages:
                raise ValueError("OCR metadata requires OCR rules and no pages.")
        elif self.operation == "page_ink":
            if (
                self.profile is not None
                or not self.pages
                or list(self.pages) != sorted(set(self.pages))
            ):
                raise ValueError("Ink measurement requires ascending unique pages and no profile.")
        elif self.profile is not None or self.pages:
            raise ValueError("Unexpected recognition fields.")
        if self.compare_orientation and (
            self.operation != "recognize"
            or self.profile.geometry is None
            or self.profile.geometry.ocr_comparison is None
        ):
            raise ValueError("The profile does not ask for an orientation comparison.")
        if self.ocr_languages and (
            self.operation != "readiness" or len(set(self.ocr_languages)) != len(self.ocr_languages)
        ):
            raise ValueError("Only a readiness job names unique OCR languages.")
        values = vars(self.limits)
        if any(isinstance(v, bool) or not math.isfinite(v) or v <= 0 for v in values.values()):
            raise ValueError("Limits must be finite and positive.")
        if self.limits.cpu_seconds_hard < self.limits.cpu_seconds_soft:
            raise ValueError("Invalid CPU limits.")
        return self


class RecognitionEngines(Record):
    ocr: Engine
    renderer: Engine


class EngineVersions(Record):
    pikepdf: str = Field(max_length=100)
    qpdf: str = Field(max_length=100)


Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class PageImage(Record):
    source_sha256: Digest
    page_number: int = Field(ge=1)
    geometry: RasterGeometry
    width_px: int = Field(gt=0, le=4096)
    height_px: int = Field(gt=0, le=4096)
    scale: float = Field(gt=0, le=1)
    color: bool
    png_sha256: Digest
    png: str = Field(max_length=MAX_PNG_BASE64)


class TransformResult(Record):
    engine_versions: EngineVersions
    removed: tuple[FeatureRemoval, ...] = Field(default=(), max_length=6400)


class InventoryResult(Record):
    # Source-only, one entry per page; omitted evidence is not an empty dependency set.
    annotation_references: PageAnnotationReferences | None = None
    # Verification-only; only explicit False proves the whole-file invariant.
    annotation_strays: bool | None = None
    # Verification responses only: False means no stale form object or page copy was found,
    # None (also when omitted) that the search was inconclusive, so verification fails closed.
    # Source inventories set False explicitly.
    form_strays: bool | None = None
    form: FormEvidence | None = FormEvidence()
    form_digest: Digest | None = form_digest(FormEvidence())
    optional_content: OptionalContent | None = OptionalContent()
    optional_content_digest: Digest | None = optional_digest(OptionalContent())
    inventory: Inventory
    page_digests: tuple[Digest, ...]
    engine_versions: EngineVersions | None = None
    features: DocumentFeaturesV4 | None = None
    catalog_settings_digest: Digest | None = None
    geometry: tuple[PageGeometry, ...] = Field(default=(), max_length=5000)
    page_links: PageLinks = ()
    has_info: bool = False
    outline: Outline | None = ()
    # Digest of the outline evidence (None when unreadable); verification responses carry
    # only this and leave outline empty, so their size does not grow with titles.
    outline_digest: Digest | None = None


class BatchVerification(Record):
    outputs: tuple[InventoryResult, ...] = Field(min_length=1, max_length=100)


class DeskewPageResult(Record):
    """One deskewed occurrence: acceptance, provenance, and the truncation margin."""

    occurrence_id: str
    accepted: bool
    reason: (
        Literal["page_class", "unbalanced", "truncation", "uncertain_paper", "annotations"] | None
    ) = None
    degrees: float
    # Fit scale of the matrix: the plan's scale (Apply) or the computed fit (compose).
    scale: float = 1.0
    matrix: tuple[float, float, float, float, float, float]
    crop_box: tuple[float, float, float, float]
    prefix_sha256: Digest
    suffix_sha256: Digest
    expected_digest: Digest
    # Smallest transformed ink distance to a CropBox edge in points; negative is outside.
    margin_pt: float | None = None

    @model_validator(mode="after")
    def _consistent(self) -> "DeskewPageResult":
        if self.accepted != (self.reason is None):
            raise ValueError("Only a rejected deskew carries a reason.")
        if not self.accepted and self.margin_pt is not None and self.reason != "truncation":
            raise ValueError("Only the truncation rejection measures a margin.")
        if not deskew.valid_scale(self.scale):
            raise ValueError("Invalid deskew scale.")
        values = (self.degrees, self.scale, self.margin_pt, *self.matrix, *self.crop_box)
        if any(isinstance(v, bool) or v is not None and not math.isfinite(v) for v in values):
            raise ValueError("Deskew geometry must be finite.")
        return self


class DeskewBatchResult(Record):
    """One entry per deskewed occurrence, in plan order."""

    pages: tuple[DeskewPageResult, ...] = Field(max_length=5000)


class WorkerSuccess(Record):
    annotation_references: PageAnnotationReferences | None = None
    annotation_strays: bool | None = None
    form_strays: bool | None = None
    form: FormEvidence | None = FormEvidence()
    form_digest: Digest | None = form_digest(FormEvidence())
    optional_content: OptionalContent | None = OptionalContent()
    optional_content_digest: Digest | None = optional_digest(OptionalContent())
    schema_version: Literal["worker/1"] = "worker/1"
    ok: Literal[True] = True
    result: (
        Inventory
        | EngineVersions
        | BatchVerification
        | ObservationSet
        | RecognitionEngines
        | Engine
        | DeskewBatchResult
        | TransformResult
        | PageImage
        | InkSet
        | ReadinessProbe
    )
    page_digests: tuple[Digest, ...] = ()
    engine_versions: EngineVersions | None = None
    features: DocumentFeaturesV4 | None = None
    catalog_settings_digest: Digest | None = None
    geometry: tuple[PageGeometry, ...] = Field(default=(), max_length=5000)
    page_links: PageLinks = ()
    has_info: bool = False
    outline: Outline | None = ()
    # Digest of the outline evidence (None when unreadable); verification responses carry
    # only this and leave outline empty, so their size does not grow with titles.
    outline_digest: Digest | None = None

    @model_validator(mode="after")
    def finite_geometry(self) -> "WorkerSuccess":
        inventories = (
            (self.result,)
            if isinstance(self.result, Inventory)
            else tuple(item.inventory for item in self.result.outputs)
            if isinstance(self.result, BatchVerification)
            else ()
        )
        if any(
            not math.isfinite(value)
            for inventory in inventories
            for page in inventory.pages
            for value in page.media_box
        ):
            raise ValueError("Invalid page geometry.")
        return self


class WorkerFailure(Record):
    schema_version: Literal["worker/1"] = "worker/1"
    ok: Literal[False] = False
    code: IsolationCode
    detail: Detail | None = None
    # Set when the worker itself caught the failure; a dead worker cannot say so (#187).
    failure: WorkerFailureKind | None = None
    # The output check that failed: required for, and only for, OUTPUT_INVALID (#207).
    # Parent and worker ship in one wheel, so a value outside the vocabulary is a protocol
    # error (fail closed), not a newer worker to be tolerated.
    check: OutputCheck | None = None

    @model_validator(mode="after")
    def valid_detail(self) -> "WorkerFailure":
        if (self.code == "OCR_UNAVAILABLE") != (self.detail in HOST_CONDITIONS):
            raise ValueError("Exactly the OCR prerequisites of the host have their own code.")
        if self.detail is not None and self.code not in ("INPUT_REJECTED", "OCR_UNAVAILABLE"):
            raise ValueError("Only rejections have details.")
        if self.failure is not None and self.code != "WORKER_CRASH":
            raise ValueError("Only worker crashes have a failure kind.")
        if (self.check is None) == (self.code == "OUTPUT_INVALID"):
            raise ValueError("Exactly the output failures name their check.")
        return self


WorkerResponse = WorkerSuccess | WorkerFailure
response_adapter = TypeAdapter(Annotated[WorkerResponse, Field(discriminator="ok")])
