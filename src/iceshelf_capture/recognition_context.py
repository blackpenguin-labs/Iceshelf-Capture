"""Per-page context handed to the child-only readers (no native imports)."""

from dataclasses import dataclass

from iceshelf_capture.models_observation import ProfileRef
from iceshelf_capture.models_recognition import RecognitionProfile


@dataclass(frozen=True)
class PageContext:
    page_number: int  # 1-based
    page_id: str  # "sha256:<source>:page:<n>", the inventory's SourcePage ID
    source_sha256: str
    profile: RecognitionProfile
    profile_ref: ProfileRef
