"""Internal geometry and cleanup wire evidence; not part of inventory/1."""

import math
from typing import Annotated

from pydantic import Field, model_validator

from iceshelf_capture.models import Record

Box = tuple[float, float, float, float]


class PageGeometry(Record):
    media_box: Box
    crop_box: Box
    bleed_box: Box
    trim_box: Box
    art_box: Box
    user_unit: float

    @model_validator(mode="after")
    def finite(self) -> "PageGeometry":
        values = (
            *self.media_box,
            *self.crop_box,
            *self.bleed_box,
            *self.trim_box,
            *self.art_box,
            self.user_unit,
        )
        if any(not math.isfinite(value) for value in values) or self.user_unit <= 0:
            raise ValueError("Invalid page geometry.")
        return self


# One tuple per page, then per Link annotation, then per explicit destination in
# that link (including /Next actions). None means a null/foreign/invalid target.
Target = Annotated[int, Field(gt=0, le=5000)] | None
PageLinks = tuple[tuple[tuple[Target, ...], ...], ...]
