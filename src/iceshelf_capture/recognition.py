"""Parent-side bounded recognition planning, verification, failure recovery and reuse."""

import os
import stat
from contextlib import nullcontext
from pathlib import Path

from iceshelf_capture import limits
from iceshelf_capture.artifact_store import ArtifactStore, DamagedArtifact
from iceshelf_capture.errors import CaptureError, IsolationError
from iceshelf_capture.geometry import raster_side
from iceshelf_capture.journal import writer_lock
from iceshelf_capture.limits import MAX_JOB_PIXELS, IsolationMode
from iceshelf_capture.models import SourcePage
from iceshelf_capture.models_observation import (
    Engine,
    Observation,
    ObservationSet,
    ProfileRef,
    TextSource,
)
from iceshelf_capture.models_recognition import RecognitionProfile, profile_digest
from iceshelf_capture.ocr_limits import MAX_LINE_TEXT, MAX_LINES, MAX_PAGE_TEXT
from iceshelf_capture.orientation_comparison import STOPPED
from iceshelf_capture.pdf_io import _snapshot
from iceshelf_capture.publication import sha256
from iceshelf_capture.recognition_cache import artifact_key, code_reader, load_page, reusable
from iceshelf_capture.recognition_geometry import (
    check_geometry,
    check_page,
    check_stored_skew,
    incomplete_geometry,
)
from iceshelf_capture.worker_protocol import RecognitionEngines, WorkerRequest, WorkerSuccess
from iceshelf_capture.worker_runner import inventory_snapshot_result, run_worker, staged_job

MAX_JOB_PAGES = 25
# Two pages, estimated at <=10 s each, leave headroom under 30 s CPU / 60 s wall.
MAX_OCR_JOB_PAGES = 2
# An orientation comparison reads a page up to three times (#85).
MAX_COMPARISON_JOB_PAGES = 1
# After these failures the parent records the page as incomplete instead of failing the run.
LIMIT_CODES = ("WORKER_TIMEOUT", "RESOURCE_LIMIT")
CONTRADICTION = "Orientation evidence contradicts its comparison, its page, or the profile."


def _estimated_pixels(page: SourcePage, dpi: float) -> int:
    """The MediaBox raster at ``dpi``, each side sized like every render (#216).

    The rendered region lies within the MediaBox, so this bounds the pixels the child takes.
    """
    x0, y0, x1, y1 = page.media_box
    scale = dpi / 72.0
    try:
        width = raster_side(min(x0, x1), max(x0, x1), scale)
        return width * raster_side(min(y0, y1), max(y0, y1), scale)
    except OverflowError:  # The child decides on the region it renders, in a job of its own.
        return MAX_JOB_PIXELS + 1


def plan_jobs(
    pages: tuple[SourcePage, ...], dpi: float, *, ocr: bool = False, compare: bool = False
) -> tuple[tuple[int, ...], ...]:
    """Bound pixel work and OCR's estimated time; the child enforces actual limits."""
    jobs, current, pixels = [], [], 0
    cap = MAX_COMPARISON_JOB_PAGES if compare else MAX_OCR_JOB_PAGES if ocr else MAX_JOB_PAGES
    for page in pages:
        need = _estimated_pixels(page, dpi)
        if current and (pixels + need > MAX_JOB_PIXELS or len(current) == cap):
            jobs.append(tuple(current))
            current, pixels = [], 0
        current.append(page.page_number)
        pixels += need
    if current:
        jobs.append(tuple(current))
    return tuple(jobs)


def _check(result: ObservationSet, digest: str, pages: tuple[int, ...], ref, profile_sha) -> None:
    allowed = {f"sha256:{digest}:page:{number}" for number in pages}
    if (
        result.operation != "recognize"
        or result.source_sha256 != digest
        or result.pages != pages
        or result.profile != ref
        or result.profile_sha256 != profile_sha
        or any(
            item.source_page_id not in allowed
            or item.source_sha256 != digest
            or item.profile != ref
            for item in result.observations
        )
    ):
        raise IsolationError("WORKER_PROTOCOL")


def _check_shape(result: ObservationSet, profile: RecognitionProfile, *, stored=False) -> None:
    allowed = set()
    if profile.ocr:
        allowed.update(("text_source", "ocr_text"))
    if profile.geometry:
        if profile.geometry.orientation:
            allowed.add("orientation")
        if profile.geometry.skew:
            allowed.add("skew")
    if profile.codes:
        allowed.add("code")
    if profile.zones:
        allowed.update(("zone_text", "registration"))
    if any(o.kind not in allowed for o in result.observations):
        raise IsolationError("WORKER_PROTOCOL")
    for page in result.pages:
        items = [o for o in result.observations if o.source_page_id.endswith(f":page:{page}")]
        sources = [o for o in items if o.kind == "text_source"]
        if len(sources) != int(profile.ocr is not None):
            raise IsolationError("WORKER_PROTOCOL")
        if (
            sources
            and sources[0].text_source.decision != "ocr"
            and any(o.kind == "ocr_text" for o in items)
        ):
            raise IsolationError("WORKER_PROTOCOL")
        check_geometry(items, profile, stored=stored)
        template = profile.zones
        active = template is not None and (template.pages is None or page in template.pages)
        registrations = [o for o in items if o.kind == "registration"]
        zones = [o for o in items if o.kind == "zone_text"]
        if len(registrations) != int(active):
            raise IsolationError("WORKER_PROTOCOL")
        expected = (
            [z.name for z in template.zones]
            if active and registrations[0].value == "matched"
            else []
        )
        if [o.engine.parameters.get("zone") for o in zones] != expected:
            raise IsolationError("WORKER_PROTOCOL")


def _check_reply(result: ObservationSet, compare: bool) -> None:
    """A successful reply is complete and holds a comparison only if the request allowed one."""
    for item in result.observations:
        if (
            # Only the parent records an incomplete page, after a failed job.
            (item.text_source is not None and item.text_source.status == "incomplete")
            or (compare and STOPPED in item.review)
            or (not compare and item.orientation_comparison is not None)
        ):
            raise IsolationError("WORKER_PROTOCOL")


def _check_ocr(result: ObservationSet, engine: Engine, profile=None) -> None:
    for page in result.pages:
        sources = [
            o
            for o in result.observations
            if o.kind == "text_source" and o.source_page_id.endswith(f":page:{page}")
        ]
        if len(sources) != 1 or sources[0].engine != engine:
            raise IsolationError("WORKER_PROTOCOL")
        source = sources[0].text_source
        if profile is not None and source.page_class is not None:
            selected = (
                profile.ocr.pages == "all"
                or source.page_class == "scanned"
                or (profile.ocr.pages == "scanned_and_hybrid" and source.page_class == "hybrid")
            )
            if source.decision != ("ocr" if selected else "text_layer"):
                raise IsolationError("WORKER_PROTOCOL")
        lines = [
            o
            for o in result.observations
            if o.kind == "ocr_text" and o.source_page_id.endswith(f":page:{page}")
        ]
        if len(lines) > MAX_LINES or sum(len(o.value or "") for o in lines) > MAX_PAGE_TEXT:
            raise IsolationError("WORKER_PROTOCOL")
    for item in result.observations:
        if item.kind == "ocr_text" and (
            item.engine != engine
            or item.raster is None
            or not item.location
            or item.confidence is None
            or item.value is None
            or len(item.value) > MAX_LINE_TEXT
        ):
            raise IsolationError("WORKER_PROTOCOL")


def _incomplete_page(profile, digest, page, ref, engine, code) -> tuple[Observation, ...]:
    """What the parent records for a page that the worker limits stopped: nothing measured."""
    return (
        *incomplete_geometry(profile, digest, page, ref, engine, code),
        Observation(
            kind="text_source",
            source_page_id=f"sha256:{digest}:page:{page}",
            source_sha256=digest,
            profile=ref,
            engine=engine,
            text_source=TextSource(
                page_class=None,
                character_count=None,
                image_coverage=None,
                decision="ocr",
                status="incomplete",
            ),
            review=(code,),
        ),
    )


def check_stored_comparison(result: ObservationSet, page: int, profile) -> None:
    """Hold a page of a stored set to the checks of a cached one when OCR may decide its turn.

    A skew with its measurements must follow from them under every profile.
    A comparison that was due and is missing is a contradiction too, and so is a missing
    orientation. An incomplete page passes only as the parent records it, without a measurement.
    """
    items = tuple(o for o in result.observations if o.source_page_id.endswith(f":page:{page}"))
    enabled = profile.geometry is not None and profile.geometry.ocr_comparison is not None
    covered = page in result.pages
    if not enabled and all(o.orientation_comparison is None for o in items):
        try:
            if not covered and any(o.skew_comparison for o in items):
                raise IsolationError("WORKER_PROTOCOL")  # measurements of a page it does not name
            check_stored_skew(items, profile)
        except (IsolationError, ValueError):
            raise CaptureError(
                "Skew evidence contradicts its measurements, its page, or the profile."
            ) from None
        try:
            check_page(items, profile.geometry)
        except IsolationError:
            raise CaptureError(CONTRADICTION) from None
        return
    if not items and not covered:
        return  # The set does not cover this page; its reader reports that.
    sources = [o for o in items if o.kind == "text_source"]
    incomplete = any(o.text_source.status == "incomplete" for o in sources)
    single = result.model_copy(update={"pages": (page,), "observations": items})
    try:
        if not covered:
            raise IsolationError("WORKER_PROTOCOL")  # observations of a page it does not name
        if incomplete:
            source = sources[0]
            check_geometry(items, profile, stored=True)
            if not any(
                items
                == _incomplete_page(
                    profile, result.source_sha256, page, source.profile, source.engine, code
                )
                for code in LIMIT_CODES
            ):
                raise IsolationError("WORKER_PROTOCOL")
            return
        _check_shape(single, profile, stored=True)
        # A comparison needs an OCR profile, and that leaves exactly one text source.
        _check_ocr(single, sources[0].engine, profile)
    except IsolationError:
        raise CaptureError(CONTRADICTION) from None


def _check_reader(result: ObservationSet, reader: str | None) -> None:
    if any(o.kind == "code" and o.engine.version != reader for o in result.observations):
        raise IsolationError("WORKER_PROTOCOL")


def recognize_pdf(
    path: Path,
    profile: RecognitionProfile,
    *,
    isolation: IsolationMode | None = None,
    store: Path | None = None,
) -> ObservationSet:
    mode = limits.DEFAULT_MODE if isolation is None else isolation
    data = _snapshot(path)
    digest = sha256(data)
    inventory = inventory_snapshot_result(data, mode=mode).inventory
    ref = ProfileRef(name=profile.name, revision=profile.revision)
    profile_sha = profile_digest(profile)
    if store is not None and profile.ocr is None:
        raise CaptureError("Recognition store requires an OCR profile.")
    if store is not None:
        if store.is_symlink() or (store / ".spcap").is_symlink():
            raise CaptureError("Recognition store must not be a symlink.")
        store.mkdir(exist_ok=True, mode=0o700)
        for directory in (store, store / ".spcap", store / ".spcap" / "artifacts"):
            if directory.exists():
                info = directory.lstat()
                if (
                    not stat.S_ISDIR(info.st_mode)
                    or info.st_uid != os.getuid()
                    or info.st_mode & 0o022
                ):
                    raise CaptureError(
                        "Recognition store must be owned by the current user and not "
                        "group/world-writable."
                    )
    cache = ArtifactStore(store) if store is not None else None
    page_results = {}
    with (
        writer_lock(store) if store is not None else nullcontext(),
        staged_job(data) as (source, _),
    ):
        engine = renderer = None
        if profile.ocr:
            response = run_worker(
                WorkerRequest(operation="ocr_info", input_path=str(source), profile=profile),
                mode=mode,
                limits=limits.DEFAULT_LIMITS,
            )
            engines = response.result
            assert isinstance(engines, RecognitionEngines)
            engine, renderer = engines.ocr, engines.renderer
        keys = {}
        if cache is not None:
            for page in inventory.pages:
                key = artifact_key(digest, page.page_number, profile, engine, renderer)
                keys[page.page_number] = key
                result = load_page(cache, key)
                if result is not None:
                    try:
                        _check(result, digest, (page.page_number,), ref, profile_sha)
                        _check_ocr(result, engine, profile)
                        _check_reader(result, code_reader(profile))
                        _check_shape(result, profile)
                    except IsolationError:
                        continue  # Untrusted local cache evidence is a miss, not a worker failure.
                    page_results[page.page_number] = result
        pending = tuple(p for p in inventory.pages if p.page_number not in page_results)

        comparing = profile.geometry is not None and profile.geometry.ocr_comparison is not None

        def execute(pages, compare=comparing):
            try:
                response = run_worker(
                    WorkerRequest(
                        operation="recognize",
                        input_path=str(source),
                        profile=profile,
                        pages=pages,
                        compare_orientation=compare,
                    ),
                    mode=mode,
                    limits=limits.DEFAULT_LIMITS,
                )
                assert isinstance(response, WorkerSuccess)
                result = response.result
                assert isinstance(result, ObservationSet)
                _check(result, digest, pages, ref, profile_sha)
                _check_shape(result, profile)
                _check_reply(result, compare)
                if engine is not None:
                    _check_ocr(result, engine, profile)
                return result.observations
            except IsolationError as error:
                if not profile.ocr or error.code not in LIMIT_CODES:
                    raise
                if len(pages) > 1:
                    return tuple(o for page in pages for o in execute((page,)))
                if compare:
                    # The comparison is optional evidence; the page text is not.
                    return execute(pages, compare=False)
                return _incomplete_page(profile, digest, pages[0], ref, engine, error.code)

        for pages in plan_jobs(
            pending,
            profile.dpi,
            ocr=profile.ocr is not None or profile.geometry is not None,
            compare=comparing,
        ):
            found = execute(pages)
            for page in pages:
                page_id = f"sha256:{digest}:page:{page}"
                result = ObservationSet(
                    operation="recognize",
                    source_sha256=digest,
                    profile=ref,
                    profile_sha256=profile_sha,
                    pages=(page,),
                    observations=tuple(o for o in found if o.source_page_id == page_id),
                )
                page_results[page] = result
                if cache is not None and reusable(result):
                    try:
                        blob = cache.put(result.model_dump_json().encode())
                    except DamagedArtifact:
                        # The store never overwrites a damaged blob, so this page stays
                        # uncached; inspect() keeps reporting the blob.
                        continue
                    cache.append(keys[page], blob)
    observations = [
        o for page in inventory.pages for o in page_results[page.page_number].observations
    ]
    return ObservationSet(
        operation="recognize",
        source_sha256=digest,
        profile=ref,
        profile_sha256=profile_sha,
        pages=tuple(p.page_number for p in inventory.pages),
        observations=tuple(observations),
    )
