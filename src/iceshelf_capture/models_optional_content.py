"""Bounded worker-only optional-content evidence; no layer names enter reports."""

from typing import Annotated

from pydantic import Field, model_validator

from iceshelf_capture.models import Record
from iceshelf_capture.publication import canonical_json, sha256

Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Structure = Annotated[str, Field(max_length=262144)]


class OptionalGroup(Record):
    name_digest: Digest
    intent: Structure
    usage_digest: Digest
    visible: bool


class OptionalSite(Record):
    # Resource-name paths, never PDF object identities or output page numbers.
    path: tuple[Annotated[str, Field(max_length=8192)], ...] = Field(max_length=96)
    group: Annotated[int, Field(ge=0, lt=4096)] | None = None
    membership: Annotated[int, Field(ge=0, lt=4096)] | None = None


class OptionalReferences(Record):
    groups: tuple[Annotated[int, Field(ge=0, lt=4096)], ...] = Field(default=(), max_length=4096)
    # Canonical tagged JSON: group references are catalog indices, never object numbers.
    memberships: tuple[Structure, ...] = Field(default=(), max_length=4096)
    sites: tuple[OptionalSite, ...] = Field(default=(), max_length=4096)

    @model_validator(mode="after")
    def canonical_sites(self):
        paths = [site.path for site in self.sites]
        if paths != sorted(set(paths)):
            raise ValueError("Optional-content sites must have unique sorted paths.")
        for site in self.sites:
            if (site.group is None) == (site.membership is None):
                raise ValueError("Each optional-content site requires exactly one target.")
            if site.group is not None and site.group not in self.groups:
                raise ValueError("Site group must be registered in the page references.")
            if site.membership is not None and site.membership >= len(self.memberships):
                raise ValueError("Site membership must be registered in the page references.")
        return self


class OptionalLink(OptionalReferences):
    targets: tuple[int | None, ...] = Field(default=(), max_length=4096)


class OptionalPage(OptionalReferences):
    # Source-only contributions allow the planner to discard deliberately removed dead links.
    static_groups: tuple[int, ...] | None = Field(default=None, max_length=4096)
    static_memberships: tuple[Structure, ...] = Field(default=(), max_length=4096)
    static_sites: tuple[OptionalSite, ...] = Field(default=(), max_length=4096)
    links: tuple[OptionalLink, ...] = Field(default=(), max_length=4096)


class OptionalConfig(Record):
    intent: Structure = '[{"name":"/View"}]'
    list_mode: Structure = '{"name":"/AllPages"}'
    order: Structure = "[]"
    radio: Structure = "[]"
    locked: Structure = "[]"
    automatic: Structure = "[]"


class OptionalContent(Record):
    groups: tuple[OptionalGroup, ...] = Field(default=(), max_length=4096)
    pages: tuple[OptionalPage, ...] = Field(default=(), max_length=5000)
    config: OptionalConfig | None = None

    @model_validator(mode="after")
    def registered_groups(self):
        if self.groups and self.config is None:
            raise ValueError("Optional-content groups require a default configuration.")
        for page in self.pages:
            if page.groups != tuple(sorted(set(page.groups))) or any(
                k >= len(self.groups) for k in page.groups
            ):
                raise ValueError("Page groups must be unique registered catalog indices.")
        return self


def optional_digest(evidence: OptionalContent | None) -> str | None:
    """None means extraction failed closed, never an empty successful observation."""
    if evidence is None:
        return None
    value = evidence.model_dump(mode="json")
    value["pages"] = [
        {
            "groups": page.groups,
            "memberships": page.memberships,
            "sites": [site.model_dump(mode="json") for site in page.sites],
        }
        for page in evidence.pages
    ]
    return sha256(canonical_json(value))
