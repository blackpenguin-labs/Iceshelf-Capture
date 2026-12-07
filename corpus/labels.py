"""Strict interchange models for the versioned corpus label file (corpus-labels/1)."""

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

# Markers are written into PDF literal strings unescaped; keep them to safe printable ASCII.
_MARKER = re.compile(r"[ -'*-\[\]-~]+", re.ASCII)


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class CorpusPage(Record):
    """One source page: expected text marker, rotation, and its disposition.

    ``text`` is the marker that independent text extraction must find on the page;
    ``None`` means the page must have no extractable text (blank page).
    A page with disposition ``exclude`` must carry a non-empty reason.
    """

    page_number: int = Field(gt=0)
    text: str | None
    rotation_clockwise: Literal[0, 90, 180, 270]
    disposition: Literal["keep", "exclude"]
    reason: str | None = None

    @model_validator(mode="after")
    def _reason_matches_disposition(self) -> "CorpusPage":
        if self.text is not None and not _MARKER.fullmatch(self.text):
            raise ValueError(
                f"Page {self.page_number}: text markers must be printable ASCII without ( ) \\."
            )
        if self.reason is not None and len(self.reason.strip()) > 500:
            raise ValueError(f"Page {self.page_number}: a reason has at most 500 characters.")
        if self.disposition == "exclude" and (self.reason is None or not self.reason.strip()):
            raise ValueError(
                f"Page {self.page_number}: an excluded page requires a non-empty reason."
            )
        if self.disposition == "keep" and self.reason is not None:
            raise ValueError(f"Page {self.page_number}: a kept page must not carry a reason.")
        return self


class ExpectedField(Record):
    """A selected text/field value expected on a specific source page."""

    name: str = Field(min_length=1)
    value: str = Field(min_length=1)
    page_number: int = Field(gt=0)


class CorpusCase(Record):
    """One synthetic case: input profile, generator, labels, and expected output."""

    case_id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*$")
    split: Literal["dev", "test"]
    series: str = Field(min_length=1)
    profile: str = Field(min_length=1)
    generator: str = Field(min_length=1)
    pages: tuple[CorpusPage, ...] = Field(min_length=1)
    expected_output_order: tuple[int, ...] = Field(min_length=1)
    documents: tuple[tuple[int, ...], ...] = Field(min_length=1)
    fields: tuple[ExpectedField, ...] = ()

    @model_validator(mode="after")
    def _pages_and_output_are_consistent(self) -> "CorpusCase":
        numbers = [page.page_number for page in self.pages]
        if numbers != list(range(1, len(self.pages) + 1)):
            raise ValueError("Source page numbers must be contiguous starting at 1.")
        kept = {page.page_number for page in self.pages if page.disposition == "keep"}
        order = list(self.expected_output_order)
        if len(order) != len(set(order)):
            raise ValueError("expected_output_order must not repeat a source page.")
        if set(order) != kept:
            raise ValueError("expected_output_order must contain exactly the kept pages.")
        self._validate_documents(kept)
        self._validate_fields(kept)
        return self

    def _validate_documents(self, kept: set[int]) -> None:
        seen: set[int] = set()
        for document in self.documents:
            if not document:
                raise ValueError("A document boundary must list at least one page.")
            if list(document) != sorted(set(document)):
                raise ValueError("Document boundary pages must be ascending without repeats.")
            for number in document:
                if number not in kept:
                    raise ValueError(
                        f"Document boundary references page {number}, "
                        "which is not a kept page of this case."
                    )
                if number in seen:
                    raise ValueError(f"Page {number} belongs to more than one document boundary.")
                seen.add(number)
        if seen != kept:
            raise ValueError("Document boundaries must cover every kept page exactly once.")

    def _validate_fields(self, kept: set[int]) -> None:
        for field in self.fields:
            if field.page_number not in kept:
                raise ValueError(
                    f"Field {field.name!r} must reference a kept page, not {field.page_number}."
                )


class CorpusLabels(Record):
    """The versioned label file for the synthetic corpus."""

    schema_version: Literal["corpus-labels/1"]
    cases: tuple[CorpusCase, ...] = Field(min_length=2)

    @model_validator(mode="after")
    def _splits_and_ids_are_consistent(self) -> "CorpusLabels":
        ids = [case.case_id for case in self.cases]
        if len(ids) != len(set(ids)):
            raise ValueError("case_id values must be unique.")
        splits = {case.split for case in self.cases}
        if splits != {"dev", "test"}:
            raise ValueError("Both splits (dev and test) must contain at least one case.")
        series_by_split: dict[str, set[str]] = {"dev": set(), "test": set()}
        for case in self.cases:
            series_by_split[case.split].add(case.series)
        shared = series_by_split["dev"] & series_by_split["test"]
        if shared:
            raise ValueError(
                f"Series must never appear in both splits; shared series: {sorted(shared)}."
            )
        return self
