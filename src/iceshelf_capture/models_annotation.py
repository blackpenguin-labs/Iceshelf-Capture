"""Bounded source annotation-reference evidence, without annotation contents."""

from typing import Annotated, Literal

from pydantic import Field

from iceshelf_capture.models import Record


class AnnotationReference(Record):
    kind: Literal["reply", "popup", "page reference", "article thread"]
    pages: tuple[Annotated[int, Field(gt=0, le=1000)], ...] = Field(max_length=1000)
    unsupported: bool = False


PageAnnotationReferences = Annotated[
    tuple[tuple[AnnotationReference, ...], ...], Field(max_length=5000)
]
