"""Bounded read-only PDF snapshots and source inventories."""

import hashlib
import io
from contextlib import ExitStack
from pathlib import Path

import pikepdf

from iceshelf_capture.batch_planning import MAX_PLAN_PAGES, validate_batch_plan
from iceshelf_capture.errors import CaptureError, output_invalid
from iceshelf_capture.form_planning import deskew_pages
from iceshelf_capture.models import Inventory, PlanV2, SourceDocument, SourcePage
from iceshelf_capture.models_features import FeatureRemoval
from iceshelf_capture.models_form import form_digest
from iceshelf_capture.models_optional_content import optional_digest
from iceshelf_capture.models_outline import outline_digest
from iceshelf_capture.native_annotation_references import annotation_references
from iceshelf_capture.native_annotation_strays import annotation_strays
from iceshelf_capture.native_catalog import settings_digest
from iceshelf_capture.native_feature_cleanup import compose_pages
from iceshelf_capture.native_features import _dict, detect
from iceshelf_capture.native_form import form_evidence
from iceshelf_capture.native_form_strays import form_strays
from iceshelf_capture.native_optional_content import optional_content
from iceshelf_capture.native_outline import destination_resolver, outline_entries
from iceshelf_capture.native_pdf_details import geometry, page_details
from iceshelf_capture.pdf_io import MAX_PAGES, _snapshot
from iceshelf_capture.planning import validate_plan
from iceshelf_capture.publication import canonical_json, sha256
from iceshelf_capture.worker_protocol import (
    EngineVersions,
    InventoryResult,
    TransformResult,
    WorkerRequest,
)


def _open(data: bytes) -> pikepdf.Pdf:
    pdf = pikepdf.open(io.BytesIO(data), attempt_recovery=False)
    if pdf.is_encrypted:
        pdf.close()
        raise CaptureError("Encrypted PDFs are not supported in this slice.")
    return pdf


def _rotation(page: pikepdf.Page) -> int:
    # /Rotate is inheritable. Do not silently ignore rotation on the page tree.
    node = page.obj
    for _ in range(64):
        if "/Rotate" in node:
            raw = node["/Rotate"]
            if not isinstance(raw, int) or isinstance(raw, bool) or raw % 90:
                raise CaptureError("Invalid PDF page rotation: expected a multiple of 90.")
            return raw % 360
        if "/Parent" not in node:
            return 0
        node = node["/Parent"]
    raise CaptureError("PDF page tree exceeds the supported inheritance depth.")


def _inventory(pdf: pikepdf.Pdf, data: bytes, *, max_pages: int = MAX_PAGES) -> Inventory:
    count = len(pdf.pages)
    if not 1 <= count <= max_pages:
        raise CaptureError(f"PDF must contain between 1 and {max_pages} pages.")
    digest = sha256(data)
    pages = tuple(
        SourcePage(
            page_id=f"sha256:{digest}:page:{index}",
            page_number=index,
            media_box=tuple(float(value) for value in page.mediabox),
            rotation_clockwise=_rotation(page),
        )
        for index, page in enumerate(pdf.pages, start=1)
    )
    return Inventory(
        source=SourceDocument(sha256=digest, size_bytes=len(data), page_count=count), pages=pages
    )


def page_digest(page: pikepdf.Page) -> str:
    """Hash ordered decoded content bytes followed by canonical float MediaBox JSON."""
    digest = hashlib.sha256()
    contents = page.obj.get("/Contents", ())
    streams = (contents,) if isinstance(contents, pikepdf.Stream) else contents
    for stream in streams:
        digest.update(stream.read_bytes())
    digest.update(canonical_json([float(value) for value in page.mediabox]))
    return digest.hexdigest()


def content_streams(page: pikepdf.Page) -> list:
    """The page's /Contents streams as a list (a single stream becomes a one-item list)."""
    contents = page.obj.get("/Contents", ())
    return [contents] if isinstance(contents, pikepdf.Stream) else list(contents)


def crop_box(page: pikepdf.Page) -> tuple[float, float, float, float]:
    """Effective CropBox in user space (pikepdf defaults it to the MediaBox)."""
    return tuple(float(value) for value in page.cropbox)


def wrapped_page_digest(page: pikepdf.Page, prefix: bytes) -> str:
    """Digest of [prefix, original streams..., S] plus the page's canonical MediaBox."""
    from iceshelf_capture import deskew

    digest = hashlib.sha256()
    digest.update(prefix)
    for stream in content_streams(page):
        digest.update(stream.read_bytes())
    digest.update(deskew.SUFFIX)
    digest.update(canonical_json([float(value) for value in page.mediabox]))
    return digest.hexdigest()


def wrap_deskew(pdf: pikepdf.Pdf, page: pikepdf.Page, degrees: float, scale: float = 1.0) -> None:
    """Wrap a derivative page's streams as [P, originals..., S] (#12b deskew)."""
    from iceshelf_capture import deskew

    matrix = deskew.deskew_matrix(degrees, crop_box(page), scale)
    page.obj["/Contents"] = pikepdf.Array(
        [
            pdf.make_stream(deskew.prefix_stream(matrix)),
            *content_streams(page),
            pdf.make_stream(deskew.SUFFIX),
        ]
    )


def inventory(path: str, *, verify_limit: int | None = None) -> InventoryResult:
    if verify_limit is None:
        data = _snapshot(Path(path))
    else:
        with Path(path).open("rb") as stream:
            data = stream.read(verify_limit + 1)
        if not data or len(data) > verify_limit:
            raise output_invalid("output_size")
    with _open(data) as pdf:
        inventory = _inventory(pdf, data, max_pages=MAX_PLAN_PAGES if verify_limit else MAX_PAGES)
        # One shared resolver: detect, page_details, and outline_entries all need it.
        resolve = destination_resolver(pdf)
        entries = outline_entries(pdf, resolve)
        layers = optional_content(pdf, resolve)
        form = form_evidence(pdf, resolve)
        features = detect(pdf, inventory.source, resolve).model_copy(
            update={
                "optional_content_configs": "/Configs" in _dict(pdf.Root.get("/OCProperties")),
                "optional_content_problem": "invalid_or_unbounded" if layers is None else None,
                "form_problem": "invalid_or_unbounded" if form is None else None,
            }
        )
        return InventoryResult(
            inventory=inventory,
            annotation_references=annotation_references(pdf) if verify_limit is None else None,
            annotation_strays=annotation_strays(pdf) if verify_limit is not None else None,
            features=features,
            catalog_settings_digest=settings_digest(pdf.Root),
            form=form if verify_limit is None else None,
            form_strays=False if verify_limit is None else form_strays(pdf),
            form_digest=form_digest(form),
            optional_content=layers if verify_limit is None else None,
            optional_content_digest=optional_digest(layers),
            geometry=tuple(geometry(page) for page in pdf.pages),
            page_links=page_details(pdf, resolve)[0],
            has_info=bool(_dict(pdf.trailer.get("/Info"))),
            # Verification responses carry only the digest, so titles never leave the worker.
            outline=entries if verify_limit is None else (),
            outline_digest=outline_digest(entries),
            page_digests=tuple(page_digest(page) for page in pdf.pages),
            engine_versions=EngineVersions(
                pikepdf=pikepdf.__version__, qpdf=pikepdf.__libqpdf_version__
            ),
        )


def _save(pdf: pikepdf.Pdf, path: str) -> None:
    # Write into the precreated, individually bound output file. pikepdf.save(path) would
    # create a sibling temp file, which the read-only sandbox root correctly forbids.
    with open(path, "r+b") as stream:
        stream.truncate(0)
        pdf.save(stream)


def transform_batch(request: WorkerRequest) -> TransformResult:
    """Re-inventory every staged input before writing any derivative."""
    removed = []
    with ExitStack() as stack:
        pdfs = []
        inventories = []
        for path in request.input_paths:
            data = _snapshot(Path(path))
            pdf = stack.enter_context(_open(data))
            pdfs.append(pdf)
            inventories.append(_inventory(pdf, data))
        if tuple(inventories) != request.expected_inventories:
            raise CaptureError("Source inventory changed.")
        assert request.batch_plan is not None
        resolved = validate_batch_plan(request.batch_plan, inventories)
        for declared, pages, path in zip(
            request.batch_plan.outputs, resolved, request.output_paths, strict=True
        ):
            with pikepdf.Pdf.new() as derivative:
                removed.extend(
                    compose_pages(
                        derivative,
                        pdfs,
                        tuple(
                            (item.input_index, item.source.page_number, item.rotation_after)
                            for item in pages
                        ),
                        declared.file_name,
                        deskew_pages(pages),
                    )
                )
                # Wrap deskewed pages only after every page is appended: pikepdf reuses an
                # already imported source page for later copies of it, so a wrapper written
                # between appends would leak onto the next plain copy of the same source.
                for item, page in zip(pages, derivative.pages, strict=True):
                    if item.deskew_degrees:
                        wrap_deskew(derivative, page, item.deskew_degrees, item.deskew_scale)
                _save(derivative, path)
    return TransformResult(
        engine_versions=EngineVersions(
            pikepdf=pikepdf.__version__, qpdf=pikepdf.__libqpdf_version__
        ),
        removed=tuple(removed),
    )


def transform(request: WorkerRequest) -> TransformResult:
    data = _snapshot(Path(request.input_path))
    removed = ()
    with _open(data) as pdf:
        actual = _inventory(pdf, data)
        if actual != request.expected_inventory:
            raise CaptureError("Source inventory changed.")
        plan = request.plan
        assert plan is not None and request.output_path is not None
        rotations = validate_plan(plan, actual)
        by_id = {page.page_id: page for page in actual.pages}
        sources = tuple(by_id[item.source_page_id] for item in plan.output_mapping)
        expected = tuple(
            (page.rotation_clockwise + rotations.get(page.page_id, 0)) % 360 for page in sources
        )
        if isinstance(plan, PlanV2):
            with pikepdf.Pdf.new() as derivative:
                removed = compose_pages(
                    derivative,
                    [pdf],
                    tuple(
                        (0, source.page_number, after)
                        for source, after in zip(sources, expected, strict=True)
                    ),
                    "result.pdf",
                )
                _save(derivative, request.output_path)
        else:
            if detect(pdf, actual.source).pdfa_claim:
                del pdf.Root["/Metadata"]
                removed = (
                    FeatureRemoval(feature="pdfa_claim", input_index=0, output_file="result.pdf"),
                )
                if not _dict(pdf.trailer.get("/Info")):
                    removed += (
                        FeatureRemoval(feature="metadata", input_index=0, output_file="result.pdf"),
                    )
            for page, after in zip(pdf.pages, expected, strict=True):
                page.rotate(after, relative=False)
            _save(pdf, request.output_path)
    return TransformResult(
        engine_versions=EngineVersions(
            pikepdf=pikepdf.__version__, qpdf=pikepdf.__libqpdf_version__
        ),
        removed=removed,
    )
