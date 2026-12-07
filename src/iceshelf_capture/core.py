"""Public facade for Inspect → explicit Plan → Apply."""

from iceshelf_capture.batch_compose import batch_plan_from_inventories, parse_layout
from iceshelf_capture.errors import DeskewRejectedError, RejectedDeskew
from iceshelf_capture.execution import apply_plan
from iceshelf_capture.ingest import ingest_once
from iceshelf_capture.intake_store import list_intakes
from iceshelf_capture.pdf_io import CaptureError, inspect_features, inspect_pdf, source_sha256
from iceshelf_capture.plan_io import check_plan, parse_plan, plan_source_hashes
from iceshelf_capture.planning import create_plan, digest_plan, plan_from_inventory
from iceshelf_capture.publication import canonical_json, sha256, write_new_json
from iceshelf_capture.watch import watch

__all__ = [
    "CaptureError",
    "DeskewRejectedError",
    "RejectedDeskew",
    "apply_plan",
    "batch_plan_from_inventories",
    "canonical_json",
    "check_plan",
    "create_plan",
    "digest_plan",
    "ingest_once",
    "inspect_features",
    "inspect_pdf",
    "list_intakes",
    "parse_layout",
    "parse_plan",
    "plan_from_inventory",
    "plan_source_hashes",
    "sha256",
    "source_sha256",
    "watch",
    "write_new_json",
]
