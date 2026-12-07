"""One invocation's eSCL evidence and producer receipt."""

from typing import Literal

from iceshelf_capture.models import Record
from iceshelf_capture.models_promote import PromoteReceipt


class ObservedJob(Record):
    state: str
    images_completed: int


class EsclReport(Record):
    schema_version: Literal["escl-pull/1"] = "escl-pull/1"
    outcome: Literal["promoted", "quarantined", "no_document", "refused", "failed"]
    job_url: str | None = None
    job_state: str | None = None
    images_completed: int | None = None
    adf_states: tuple[str, ...] = ()
    job_observations: tuple[ObservedJob, ...] = ()
    document_count: int = 0
    document_sizes: tuple[int, ...] = ()
    reason: str | None = None
    error: str | None = None
    receipt: PromoteReceipt | None = None
    quarantine_receipts: tuple[PromoteReceipt, ...] = ()
    recovered: tuple[PromoteReceipt, ...] = ()


EXIT_CODES = {"promoted": 0, "quarantined": 2, "no_document": 3, "refused": 3, "failed": 4}
LOCK_EXIT_CODE = 5
