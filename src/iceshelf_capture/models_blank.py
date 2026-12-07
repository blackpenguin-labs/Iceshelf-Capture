"""Page ink evidence and the explicit blank-page rule; no page content (#145).

Released ``observation/1``, ``recognition-profile/1``, and ``proposal/1-2`` do not change, as in
the #68 pattern: a blank page reaches a proposal only as an ordinary exclusion whose reason names
this evidence and policy.
"""

from typing import Annotated, Literal

from pydantic import Field

from iceshelf_capture.models import Record
from iceshelf_capture.models_observation import Engine, Sha256

# ``ink/1``: 100 dpi grayscale as displayed, 3 % of each side cropped off, a 3x3 box filter
# against scan noise, and ink is every pixel more than 8 levels from the page's median.
# A new value is a new measurement, so old evidence never reads as the new one.
Measurement = Literal["ink/1"]


class PageInk(Record):
    source_page_id: str
    background: int = Field(ge=0, le=255)
    ink_share: float = Field(ge=0, le=1, allow_inf_nan=False)
    # Largest side of the largest connected ink component in pixels; None when the page holds
    # too much ink for that to matter, so it is not measured.
    largest_extent_px: int | None = Field(ge=0)
    text_chars: int = Field(ge=0)
    annotations: int = Field(ge=0)


class InkSet(Record):
    schema_version: Literal["ink-set/1"] = "ink-set/1"
    measurement: Measurement = "ink/1"
    source_sha256: Sha256
    engine: Engine
    pages: tuple[PageInk, ...] = Field(min_length=1, max_length=1000)


class BlankPolicy(Record):
    """Explicit owner rule. Every limit must hold for a page to count as blank."""

    schema_version: Literal["blank-policy/1"] = "blank-policy/1"
    # Paper is bright: a dark or solid page with no contrast is content, not a blank sheet.
    min_background: Annotated[int, Field(ge=128, le=255)]
    max_ink_share: Annotated[float, Field(gt=0, le=0.01, allow_inf_nan=False)]
    max_extent_px: Annotated[int, Field(ge=1, le=50)]
