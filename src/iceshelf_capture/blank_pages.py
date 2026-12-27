"""Parent side of blank-page evidence: measure in the worker, decide from evidence only (#145).

The rule is one-sided on purpose. A kept blank page is harmless and a dropped page with content is
not, so every doubt keeps the page: anything OCR read, any code or zone value, a text layer, an
annotation, or more than a speck of ink.
"""

from collections.abc import Sequence
from pathlib import Path

from iceshelf_capture import limits
from iceshelf_capture.errors import CaptureError, IsolationError
from iceshelf_capture.limits import IsolationMode
from iceshelf_capture.models_blank import BlankPolicy, InkSet, PageInk
from iceshelf_capture.models_observation import Observation
from iceshelf_capture.pdf_io import _snapshot
from iceshelf_capture.proposal_boundaries import digest as model_digest
from iceshelf_capture.publication import sha256
from iceshelf_capture.recognition import plan_jobs
from iceshelf_capture.worker_protocol import WorkerRequest, WorkerSuccess
from iceshelf_capture.worker_runner import inventory_snapshot, run_worker, staged_job

DPI = 100.0  # native_ink.DPI; the parent never imports native modules


def measure_ink(path: Path, *, isolation: IsolationMode | None = None) -> InkSet:
    """Measure every page of one PDF in the isolated worker, in renderer-budgeted jobs."""
    mode = limits.DEFAULT_MODE if isolation is None else isolation
    data = _snapshot(path)
    source = sha256(data)
    inventory = inventory_snapshot(data, mode=mode)
    numbers = tuple(page.page_number for page in inventory.pages)
    found: list[PageInk] = []
    engine = None
    with staged_job(data) as (staged, _):
        for pages in plan_jobs(inventory.pages, DPI, ocr=False):
            response = run_worker(
                WorkerRequest(operation="page_ink", input_path=str(staged), pages=pages),
                mode=mode,
                limits=limits.DEFAULT_LIMITS,
            )
            if not isinstance(response, WorkerSuccess) or not isinstance(response.result, InkSet):
                raise IsolationError("WORKER_PROTOCOL")
            if response.result.source_sha256 != source or engine not in (
                None,
                response.result.engine,
            ):
                raise IsolationError("WORKER_PROTOCOL")
            engine = response.result.engine
            found.extend(response.result.pages)
    if [item.source_page_id for item in found] != [
        f"sha256:{source}:page:{number}" for number in numbers
    ]:
        raise IsolationError("WORKER_PROTOCOL")
    return InkSet(source_sha256=source, engine=engine, pages=tuple(found))


def validate_set(ink: InkSet, source_sha: str, pages: Sequence) -> dict[str, PageInk]:
    """Evidence must cover exactly this input's pages, in order; foreign evidence is rejected."""
    if ink.source_sha256 != source_sha or [p.source_page_id for p in ink.pages] != [
        page.page_id for page in pages
    ]:
        raise CaptureError("Ink evidence source or page mismatch.")
    return {record.source_page_id: record for record in ink.pages}


def is_blank(
    policy: BlankPolicy, record: PageInk, observations: Sequence[Observation] = ()
) -> bool:
    """True only if the image, the PDF, and recognition all agree that nothing is on the page."""
    return (
        record.text_chars == 0
        and record.annotations == 0
        and record.background >= policy.min_background
        and record.ink_share <= policy.max_ink_share
        and record.largest_extent_px is not None
        and record.largest_extent_px <= policy.max_extent_px
        and not any(
            item.kind == "code"
            # Recognition that did not finish, or that reported a doubt, read nothing reliably.
            # Orientation and skew are measured on text, so a blank page leaves them in doubt.
            or (item.kind in ("text_source", "ocr_text", "zone_text") and bool(item.review))
            or (item.text_source is not None and item.text_source.status == "incomplete")
            or (item.value is not None and any(char.isalnum() for char in item.value))
            for item in observations
        )
    )


def exclusion_reason(policy: BlankPolicy, ink: InkSet, record: PageInk) -> str:
    return (
        f"Blank page; ink share {record.ink_share:.6f}; largest extent "
        f"{record.largest_extent_px} px; policy sha256:{model_digest(policy)}; "
        f"evidence sha256:{model_digest(ink)}"
    )
