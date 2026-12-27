"""Bounded worker-only AcroForm evidence; digests only, no field names or values."""

from typing import Annotated, Literal

from pydantic import Field, model_validator

from iceshelf_capture.models import Record
from iceshelf_capture.publication import canonical_json, sha256

Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Flags = Annotated[int, Field(ge=0, lt=2**32)]
Coordinate = Annotated[float, Field(allow_inf_nan=False)]
PageNumber = Annotated[int, Field(ge=1, le=5000)]

MAX_FIELDS = 4096
MAX_WIDGETS = 4096


class FormWidget(Record):
    page: PageNumber
    # Position among the widgets of this page's /Annots, not among all annotations.
    position: Annotated[int, Field(ge=0, lt=MAX_WIDGETS)]
    rect: tuple[Coordinate, Coordinate, Coordinate, Coordinate]
    flags: Flags = 0
    state_digest: Digest | None = None
    appearance_digest: Digest | None = None
    characteristics_digest: Digest | None = None
    # Digest of the presentation keys /BS /Border /H /DA /Q the widget carries itself.
    presentation_digest: Digest | None = None
    # A kept in-document GoTo as a page number of the same document, else None.
    goto: PageNumber | None = None
    # A widget action other than the kept GoTo, an /AA, or a /Next chain is present.
    actions: bool = False


class FormField(Record):
    # Partial-name digests of the nodes carrying a /T, root first.
    path: tuple[Digest, ...] = Field(min_length=1, max_length=33)
    field_type: Literal["Btn", "Tx", "Ch", "Sig"]
    flags: Flags = 0
    value_digest: Digest | None = None
    default_digest: Digest | None = None
    appearance_string_digest: Digest | None = None
    options_digest: Digest | None = None
    quadding: Annotated[int, Field(ge=0, le=2)] | None = None
    max_length: Annotated[int, Field(ge=0, lt=2**31)] | None = None
    # A field action (or one of an ancestor) other than a widget's own is present.
    actions: bool = False
    # Digest over the other field-dictionary keys of every node in the path (None: none).
    extra_digest: Digest | None = None
    widgets: tuple[FormWidget, ...] = Field(default=(), max_length=MAX_WIDGETS)


class FormResource(Record):
    # Resource category and name of the AcroForm /DR, for example /Font and /Helv.
    category: Annotated[str, Field(max_length=256)]
    name: Annotated[str, Field(max_length=256)]
    digest: Digest


class LinkAction(Record):
    page: PageNumber
    # Position among the Link annotations of this page's /Annots, as in the page_links evidence.
    position: Annotated[int, Field(ge=0)]


class FormEvidence(Record):
    fields: tuple[FormField, ...] = Field(default=(), max_length=MAX_FIELDS)
    need_appearances: bool = False
    resources: tuple[FormResource, ...] = Field(default=(), max_length=MAX_FIELDS)
    # The AcroForm carries a /CO calculation order.
    calculation_order: bool = False
    # Pages with a ResetForm, SubmitForm, ImportData, or Hide action in the page /AA or on an
    # annotation that is neither a widget nor a link: source pages for a source, output pages
    # for an output.
    page_actions: tuple[PageNumber, ...] = Field(default=(), max_length=5000)
    # Links with such an action. They are listed one by one because composition removes a link
    # whose target leaves the output, and its action goes with it.
    link_actions: tuple[LinkAction, ...] = ()

    @model_validator(mode="after")
    def canonical_form(self):
        keys = [(r.category, r.name) for r in self.resources]
        if keys != sorted(set(keys)):
            raise ValueError("Form resources must have unique sorted keys.")
        if self.page_actions != tuple(sorted(set(self.page_actions))):
            raise ValueError("Form page actions must be ascending, unique page numbers.")
        links = [(link.page, link.position) for link in self.link_actions]
        if links != sorted(set(links)):
            raise ValueError("Form link actions must be ascending and unique.")
        places = [(w.page, w.position) for f in self.fields for w in f.widgets]
        if len(places) > MAX_WIDGETS or len(places) != len(set(places)):
            raise ValueError("Form widgets must occupy unique places within the bound.")
        return self


def form_digest(evidence: FormEvidence | None) -> str | None:
    """None means extraction failed closed, never an empty successful observation."""
    if evidence is None:
        return None
    return sha256(canonical_json(evidence.model_dump(mode="json")))
