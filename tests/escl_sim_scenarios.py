"""Ready-made scenarios and variant scenario builders for eSCL device simulation."""

from __future__ import annotations

from tests.escl_sim_types import (
    DocumentResponse,
    NextDocumentResponse,
    Scenario,
    StatusResponse,
    StreamingResponse,
    TimelineStep,
    TlsMaterial,
    TruncatedResponse,
    labeled_duplex_pdf,
    minimal_jpeg,
    synthetic_pdf,
)


def e1_one_sheet(delay: float = 0.0) -> Scenario:
    """E1: One simplex sheet yielding 1 PDF page; Completed with ImagesCompleted=1."""
    return Scenario(
        initial_pwg_state="Idle",
        initial_adf_state="ScannerAdfLoaded",
        create_job_status=201,
        timeline=[
            TimelineStep(
                "Processing", 1, "ScannerAdfProcessing", pwg_state="Processing", at_seconds=0.0
            ),
            TimelineStep(
                "Completed",
                1,
                "ScannerAdfEmpty",
                pwg_state="Idle",
                at_seconds=delay,
                after_documents=1,
            ),
        ],
        next_documents=[DocumentResponse(data=synthetic_pdf(1), delay=delay)],
        delete_status=404,
    )


def e2_duplex_stack(
    sheets: int = 13, delay: float = 0.0, advance_on_poll: bool = False
) -> Scenario:
    """E2: Duplex stack of N sheets yielding 1 PDF with 2*N pages; ImagesCompleted counts up."""
    total_images = max(1, 2 * sheets)
    timeline: list[TimelineStep] = []
    if advance_on_poll:
        for img in range(1, total_images + 1):
            timeline.append(
                TimelineStep("Processing", img, "ScannerAdfProcessing", pwg_state="Processing")
            )
        timeline.append(
            TimelineStep(
                "Completed", total_images, "ScannerAdfEmpty", pwg_state="Idle", after_documents=1
            )
        )
    elif delay > 0.0:
        step_interval = delay / total_images
        for img in range(1, total_images + 1):
            timeline.append(
                TimelineStep(
                    "Processing",
                    img,
                    "ScannerAdfProcessing",
                    pwg_state="Processing",
                    at_seconds=img * step_interval,
                )
            )
        timeline.append(
            TimelineStep(
                "Completed",
                total_images,
                "ScannerAdfEmpty",
                pwg_state="Idle",
                at_seconds=delay,
                after_documents=1,
            )
        )
    else:
        timeline = [
            TimelineStep(
                "Processing",
                total_images,
                "ScannerAdfProcessing",
                pwg_state="Processing",
                at_seconds=0.0,
            ),
            TimelineStep(
                "Completed",
                total_images,
                "ScannerAdfEmpty",
                pwg_state="Idle",
                at_seconds=0.0,
                after_documents=1,
            ),
        ]

    return Scenario(
        initial_pwg_state="Idle",
        initial_adf_state="ScannerAdfLoaded",
        create_job_status=201,
        timeline=timeline,
        next_documents=[DocumentResponse(data=synthetic_pdf(total_images), delay=delay)],
        delete_status=404,
        advance_on_poll=advance_on_poll,
    )


def e3_panel_cancel(cancel_delay: float = 0.0) -> Scenario:
    """E3: Job canceled from panel; NextDocument returns 404, Canceled, ImagesCompleted=0."""
    timeline = (
        [
            TimelineStep(
                "Processing", 0, "ScannerAdfProcessing", pwg_state="Processing", at_seconds=0.0
            ),
            TimelineStep(
                "Canceled", 0, "ScannerAdfLoaded", pwg_state="Idle", at_seconds=cancel_delay
            ),
        ]
        if cancel_delay > 0.0
        else [TimelineStep("Canceled", 0, "ScannerAdfLoaded", pwg_state="Idle", at_seconds=0.0)]
    )
    return Scenario(
        initial_pwg_state="Idle",
        initial_adf_state="ScannerAdfLoaded",
        create_job_status=201,
        timeline=timeline,
        next_documents=[],
        delete_status=404,
    )


def e6_empty_adf() -> Scenario:
    """E6: Job started with empty ADF; 201 on create, NextDocument 404, Aborted."""
    return Scenario(
        initial_pwg_state="Idle",
        initial_adf_state="ScannerAdfEmpty",
        create_job_status=201,
        timeline=[TimelineStep("Aborted", 0, "ScannerAdfEmpty", pwg_state="Idle", at_seconds=0.0)],
        next_documents=[],
        delete_status=404,
    )


def blocking_next_document(delay: float = 60.0, pages: int = 1) -> Scenario:
    """Variant: NextDocument blocks for `delay` seconds before serving document."""
    return Scenario(
        initial_pwg_state="Idle",
        initial_adf_state="ScannerAdfLoaded",
        create_job_status=201,
        timeline=[
            TimelineStep(
                "Processing", pages, "ScannerAdfProcessing", pwg_state="Processing", at_seconds=0.0
            ),
            TimelineStep(
                "Completed",
                pages,
                "ScannerAdfEmpty",
                pwg_state="Idle",
                at_seconds=delay,
                after_documents=1,
            ),
        ],
        next_documents=[DocumentResponse(data=synthetic_pdf(pages), delay=delay)],
        delete_status=404,
    )


def retries_503_then_success(
    retries: int = 2,
    retry_after: int | None = None,
    delay: float = 0.0,
    pages: int = 1,
) -> Scenario:
    """Variant: NextDocument answers 503 `retries` times, then succeeds with a document."""
    headers = {"Retry-After": str(retry_after)} if retry_after is not None else None
    responses: list[NextDocumentResponse] = [
        StatusResponse(status=503, headers=headers) for _ in range(retries)
    ]
    responses.append(DocumentResponse(data=synthetic_pdf(pages), delay=delay))
    return Scenario(
        initial_pwg_state="Idle",
        initial_adf_state="ScannerAdfLoaded",
        create_job_status=201,
        timeline=[
            TimelineStep(
                "Processing", pages, "ScannerAdfProcessing", pwg_state="Processing", at_seconds=0.0
            ),
            TimelineStep(
                "Completed",
                pages,
                "ScannerAdfEmpty",
                pwg_state="Idle",
                at_seconds=delay,
                after_documents=1,
            ),
        ],
        next_documents=responses,
        delete_status=404,
    )


def malformed_scanner_status() -> Scenario:
    """Variant: ScannerStatus returns malformed XML."""
    return Scenario(
        initial_pwg_state="Idle",
        initial_adf_state="ScannerAdfLoaded",
        create_job_status=201,
        timeline=[TimelineStep("Processing", 1, "ScannerAdfProcessing")],
        next_documents=[DocumentResponse(data=synthetic_pdf(1))],
        malformed_scanner_status_xml=True,
    )


def images_completed_mismatch(pdf_pages: int = 2, reported_images: int = 5) -> Scenario:
    """Variant: Document has `pdf_pages` pages but ScannerStatus reports `reported_images`."""
    return Scenario(
        initial_pwg_state="Idle",
        initial_adf_state="ScannerAdfLoaded",
        create_job_status=201,
        timeline=[
            TimelineStep(
                "Processing",
                reported_images,
                "ScannerAdfProcessing",
                pwg_state="Processing",
                at_seconds=0.0,
            ),
            TimelineStep(
                "Completed",
                reported_images,
                "ScannerAdfEmpty",
                pwg_state="Idle",
                at_seconds=0.0,
                after_documents=1,
            ),
        ],
        next_documents=[DocumentResponse(data=synthetic_pdf(pdf_pages))],
        delete_status=404,
    )


def jam_or_multipick_adf(
    adf_state: str = "ScannerAdfMultipickDetected", delay: float = 0.0
) -> Scenario:
    """Variant: ScannerStatus reports a jam, mispick, or multipick AdfState during the job."""
    return Scenario(
        initial_pwg_state="Idle",
        initial_adf_state="ScannerAdfLoaded",
        create_job_status=201,
        timeline=[
            TimelineStep("Processing", 1, adf_state, pwg_state="Stopped", at_seconds=0.0),
            TimelineStep("Aborted", 1, adf_state, pwg_state="Stopped", at_seconds=delay),
        ],
        next_documents=[StatusResponse(status=404, delay=delay)],
        delete_status=404,
    )


def two_documents_in_job(pages1: int = 1, pages2: int = 1, delay: float = 0.0) -> Scenario:
    """Variant: NextDocument returns two separate PDF documents before returning 404."""
    total_images = pages1 + pages2
    return Scenario(
        initial_pwg_state="Idle",
        initial_adf_state="ScannerAdfLoaded",
        create_job_status=201,
        timeline=[
            TimelineStep(
                "Processing", pages1, "ScannerAdfProcessing", pwg_state="Processing", at_seconds=0.0
            ),
            TimelineStep(
                "Completed",
                total_images,
                "ScannerAdfEmpty",
                pwg_state="Idle",
                at_seconds=delay,
                after_documents=2,
            ),
        ],
        next_documents=[
            DocumentResponse(data=synthetic_pdf(pages1), delay=delay),
            DocumentResponse(data=synthetic_pdf(pages2), delay=delay),
        ],
        delete_status=404,
    )


def oversized_document(
    total_bytes: int = 150 * 1024 * 1024,
    chunk_size: int = 64 * 1024,
    delay: float = 0.0,
) -> Scenario:
    """Variant: Stream N bytes in chunks without loading them into memory."""
    return Scenario(
        initial_pwg_state="Idle",
        initial_adf_state="ScannerAdfLoaded",
        create_job_status=201,
        timeline=[
            TimelineStep(
                "Processing", 1, "ScannerAdfProcessing", pwg_state="Processing", at_seconds=0.0
            )
        ],
        next_documents=[
            StreamingResponse(total_bytes=total_bytes, chunk_size=chunk_size, delay=delay)
        ],
        delete_status=404,
    )


def duplex_ordered_stack(sheets: int = 3, *, blank_backs: set[int] | None = None) -> Scenario:
    """Multi-sheet duplex stack with distinct side labels and optional blank backs."""
    blanks = blank_backs or set()
    a4 = (595.28, 841.89)
    pages: list[tuple[str | None, tuple[float, float]]] = []
    for sheet in range(1, max(1, sheets) + 1):
        pages.append((f"S{sheet}-F", a4))
        pages.append((None if sheet in blanks else f"S{sheet}-B", a4))
    total = len(pages)
    return Scenario(
        timeline=[
            TimelineStep("Processing", total, "ScannerAdfProcessing", pwg_state="Processing"),
            TimelineStep(
                "Completed", total, "ScannerAdfEmpty", pwg_state="Idle", after_documents=1
            ),
        ],
        next_documents=[DocumentResponse(data=labeled_duplex_pdf(pages))],
    )


def mixed_and_long_pages_stack() -> Scenario:
    """Three-page PDF mixing A4, A5, and a 2x-A4 long sheet within the configured profile."""
    pages = [
        ("PAGE-A4", (595.28, 841.89)),
        ("PAGE-A5", (419.53, 595.28)),
        ("PAGE-LONG", (595.28, 1683.78)),
    ]
    return Scenario(
        timeline=[
            TimelineStep("Processing", 3, "ScannerAdfProcessing", pwg_state="Processing"),
            TimelineStep("Completed", 3, "ScannerAdfEmpty", pwg_state="Idle", after_documents=1),
        ],
        next_documents=[DocumentResponse(data=labeled_duplex_pdf(pages))],
    )


def standby_down_device(pwg_state: str = "Down") -> Scenario:
    """Device in standby/stopped state refuses jobs at precheck."""
    return Scenario(initial_pwg_state=pwg_state, initial_adf_state="ScannerAdfLoaded")


def standby_wake_then_ready(retries: int = 2, retry_after: int = 0) -> Scenario:
    """ScannerStatus returns 503 while waking from standby, then becomes ready."""
    headers = {"Retry-After": str(retry_after)}
    scenario = e1_one_sheet()
    scenario.status_responses = [
        StatusResponse(status=503, headers=headers) for _ in range(retries)
    ]
    return scenario


def create_rejected(status: int = 409) -> Scenario:
    """Device rejects POST /eSCL/ScanJobs (e.g. unsupported format/option or busy)."""
    return Scenario(create_job_status=status)


def unsupported_jpeg_document() -> Scenario:
    """Device ignores application/pdf and returns JPEG bytes on NextDocument."""
    return Scenario(
        timeline=[
            TimelineStep("Processing", 1, "ScannerAdfProcessing", pwg_state="Processing"),
            TimelineStep("Completed", 1, "ScannerAdfEmpty", pwg_state="Idle", after_documents=1),
        ],
        next_documents=[DocumentResponse(data=minimal_jpeg(), content_type="image/jpeg")],
    )


def panel_cancel_with_partial_document(pages: int = 2) -> Scenario:
    """Panel cancel after a parseable partial PDF was already transferred."""
    pdf = labeled_duplex_pdf([(f"PARTIAL-{i}", (595.28, 841.89)) for i in range(1, pages + 1)])
    return Scenario(
        timeline=[
            TimelineStep("Processing", pages, "ScannerAdfProcessing", pwg_state="Processing"),
            TimelineStep(
                "Canceled", pages, "ScannerAdfLoaded", pwg_state="Idle", after_documents=1
            ),
        ],
        next_documents=[DocumentResponse(data=pdf)],
    )


def partial_transfer(mode: str = "content_length") -> Scenario:
    """NextDocument aborts mid-transfer under Content-Length, chunked, or close-delimited mode."""
    full_pdf = labeled_duplex_pdf([("FULL-PAGE", (595.28, 841.89))])
    prefix = full_pdf[: max(64, len(full_pdf) // 2)]
    if mode == "content_length":
        resp = TruncatedResponse(data=prefix, declared_length=len(full_pdf))
    elif mode == "chunked":
        resp = TruncatedResponse(data=prefix, chunked=True)
    elif mode == "close_delimited":
        resp = TruncatedResponse(data=prefix)
    else:
        raise ValueError(f"Unknown partial_transfer mode: {mode}")
    return Scenario(
        timeline=[
            TimelineStep("Processing", 1, "ScannerAdfProcessing", pwg_state="Processing"),
            TimelineStep("Completed", 1, "ScannerAdfEmpty", pwg_state="Idle", after_documents=1),
        ],
        next_documents=[resp],
    )


def oversized_scanner_status() -> Scenario:
    """ScannerStatus returns a response larger than XML_LIMIT (1 MiB)."""
    return Scenario(
        status_responses=[
            StatusResponse(
                status=200,
                headers={"Content-Type": "text/xml; charset=utf-8"},
                body=b"x" * (1024 * 1024 + 64),
            )
        ]
    )


def duplicate_job_info_status() -> Scenario:
    """ScannerStatus emits two JobInfo records for the active job URI."""
    scenario = e1_one_sheet()
    scenario.duplicate_job_info = True
    return scenario


def mid_job_cert_swap(other_tls: TlsMaterial) -> Scenario:
    """Server switches to another TLS certificate immediately after POST /eSCL/ScanJobs."""
    scenario = e1_one_sheet()
    scenario.swap_tls_after_create = other_tls
    return scenario
