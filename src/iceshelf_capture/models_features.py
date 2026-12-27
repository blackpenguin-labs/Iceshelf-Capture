"""Separate, source-bound PDF feature observations; inventory/1 stays unchanged."""

from typing import Annotated, Literal

from pydantic import Field, model_validator

from iceshelf_capture.models import Record, SourceDocument

PageNumbers = Annotated[tuple[Annotated[int, Field(gt=0)], ...], Field(max_length=5000)]


class DocumentFeatures(Record):
    schema_version: Literal["features/1", "features/2", "features/3"] = "features/3"
    source: SourceDocument
    signatures: bool = False
    acroform: bool = False
    xfa: bool = False
    structure_tree: bool = False
    optional_content: bool = False
    optional_content_configs: bool = False
    optional_content_problem: Literal["invalid_or_unbounded"] | None = None
    form_problem: Literal["invalid_or_unbounded"] | None = None
    embedded_files: bool = False
    javascript: bool = False
    open_action: bool = False
    outlines: bool = False
    named_destinations: bool = False
    page_labels: bool = False
    output_intents: bool = False
    portfolio: bool = False
    pdfa_claim: bool = False
    metadata: bool = False
    named_destination_link_pages: PageNumbers = ()
    page_action_pages: PageNumbers = ()
    struct_parent_pages: PageNumbers = ()
    dead_link_pages: PageNumbers = ()

    @model_validator(mode="after")
    def ordered_pages(self) -> "DocumentFeatures":
        for pages in (
            self.named_destination_link_pages,
            self.page_action_pages,
            self.struct_parent_pages,
            self.dead_link_pages,
        ):
            if pages != tuple(sorted(set(pages))) or any(
                page > self.source.page_count for page in pages
            ):
                raise ValueError("Feature pages must be ascending, unique source page numbers.")
        return self


CatalogKind = Literal["language", "page_layout", "page_mode", "uri_base", "viewer_preferences"]


class CatalogEntries(Record):
    """Evidence about entries a fresh document catalog does not inherit."""

    kinds: tuple[CatalogKind, ...] = Field(max_length=5)
    unknown_entries: int = Field(ge=0)

    @model_validator(mode="after")
    def unique_kinds(self) -> "CatalogEntries":
        if self.kinds != tuple(sorted(set(self.kinds))):
            raise ValueError("Catalog kinds must be unique and sorted.")
        return self


class DocumentFeaturesV4(DocumentFeatures):
    """Every field is required: a report that lost one must not read as "feature absent"."""

    schema_version: Literal["features/4"]
    catalog: CatalogEntries
    signatures: bool
    acroform: bool
    xfa: bool
    structure_tree: bool
    optional_content: bool
    optional_content_configs: bool
    optional_content_problem: Literal["invalid_or_unbounded"] | None
    form_problem: Literal["invalid_or_unbounded"] | None
    embedded_files: bool
    javascript: bool
    open_action: bool
    outlines: bool
    named_destinations: bool
    page_labels: bool
    output_intents: bool
    portfolio: bool
    pdfa_claim: bool
    metadata: bool
    named_destination_link_pages: PageNumbers
    page_action_pages: PageNumbers
    struct_parent_pages: PageNumbers
    dead_link_pages: PageNumbers


RemovalFeatureV1 = Literal[
    "structure_tree",
    "embedded_files",
    "javascript",
    "open_action",
    "outlines",
    "named_destinations",
    "page_labels",
    "output_intents",
    "metadata",
    "pdfa_claim",
    "dead_links",
]


RemovalFeatureV2 = Literal[
    "structure_tree",
    "embedded_files",
    "javascript",
    "open_action",
    "outlines",
    "outline_items",
    "named_destinations",
    "page_labels",
    "output_intents",
    "metadata",
    "pdfa_claim",
    "dead_links",
]


RemovalFeatureV3 = Literal[RemovalFeatureV2, "optional_content_configs"]


RemovalFeature = Literal[RemovalFeatureV3, "form_actions", "form_fields"]


class FeatureRemovalV1(Record):
    feature: RemovalFeatureV1
    input_index: int = Field(ge=0, lt=32)
    output_file: str = Field(pattern=r"^result(?:-[1-9][0-9]*)?\.pdf$")
    output_pages: PageNumbers = ()

    @model_validator(mode="after")
    def valid_pages(self) -> "FeatureRemovalV1":
        if self.output_pages != tuple(sorted(set(self.output_pages))):
            raise ValueError("Removal pages must be ascending and unique.")
        if bool(self.output_pages) != (self.feature == "dead_links"):
            raise ValueError("Only dead-link removals require output pages.")
        return self


class FeatureRemovalV2(FeatureRemovalV1):
    feature: RemovalFeatureV2


class FeatureRemovalV3(FeatureRemovalV1):
    feature: RemovalFeatureV3


class FeatureRemoval(FeatureRemovalV1):
    feature: RemovalFeature


class FeatureReportV1(Record):
    schema_version: Literal["feature-report/1"] = "feature-report/1"
    plan_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    inputs: tuple[DocumentFeatures, ...] = Field(min_length=1, max_length=32)
    removed: tuple[FeatureRemovalV1, ...] = Field(max_length=40000)

    @model_validator(mode="after")
    def bound_inputs(self) -> "FeatureReportV1":
        keys = [(r.output_file, r.input_index, r.feature) for r in self.removed]
        if len(keys) != len(set(keys)) or any(
            r.input_index >= len(self.inputs) for r in self.removed
        ):
            raise ValueError("Removals must uniquely reference report inputs and outputs.")
        return self


class FeatureReportV2(FeatureReportV1):
    schema_version: Literal["feature-report/2"] = "feature-report/2"
    removed: tuple[FeatureRemovalV2, ...] = Field(max_length=40000)


class FeatureReportV3(FeatureReportV1):
    schema_version: Literal["feature-report/3"] = "feature-report/3"
    removed: tuple[FeatureRemovalV3, ...] = Field(max_length=40000)


class FeatureReport(FeatureReportV1):
    schema_version: Literal["feature-report/4"] = "feature-report/4"
    removed: tuple[FeatureRemoval, ...] = Field(max_length=40000)


class CatalogLoss(CatalogEntries):
    input_index: int = Field(ge=0, lt=32)
    output_file: str = Field(pattern=r"^result(?:-[1-9][0-9]*)?\.pdf$")


class FeatureReportV5(FeatureReport):
    schema_version: Literal["feature-report/5"] = "feature-report/5"
    inputs: tuple[DocumentFeaturesV4, ...] = Field(min_length=1, max_length=32)
    catalog_losses: tuple[CatalogLoss, ...] = Field(max_length=3200)

    @model_validator(mode="after")
    def bound_catalog_losses(self) -> "FeatureReportV5":
        seen = set()
        for loss in self.catalog_losses:
            key = (loss.output_file, loss.input_index)
            if key in seen or loss.input_index >= len(self.inputs):
                raise ValueError(
                    "Catalog losses must uniquely reference report inputs and outputs."
                )
            seen.add(key)
            source = self.inputs[loss.input_index].catalog
            if not (loss.kinds or loss.unknown_entries) or (
                loss.kinds != source.kinds or loss.unknown_entries != source.unknown_entries
            ):
                raise ValueError("Catalog loss must match the contributing input.")
        return self

    def matches_catalog_plan(self, plan) -> bool:
        """Check completeness and attribution against the ordered inputs and output pages."""
        if plan.schema_version == "plan/1":
            return not self.catalog_losses
        if plan.schema_version == "plan/2":
            contributors = [("result.pdf", {0})]
        else:
            indices = {item.input_id: i for i, item in enumerate(plan.inputs)}
            contributors = []
            for output in plan.outputs:
                used = {page.source_page_id.partition(":page:")[0] for page in output.pages}
                if not used.issubset(indices):
                    return False
                contributors.append((output.file_name, {indices[key] for key in used}))
        if len(self.inputs) != (len(plan.inputs) if hasattr(plan, "inputs") else 1):
            return False
        expected = {
            (name, i)
            for name, used in contributors
            for i in used
            if self.inputs[i].catalog.kinds or self.inputs[i].catalog.unknown_entries
        }
        return {(loss.output_file, loss.input_index) for loss in self.catalog_losses} == expected
