"""One-request native worker. Resource limits precede all native imports."""

import os
import resource
import signal
import sys
import time
from typing import get_args

from iceshelf_capture.errors import CaptureError, IsolationError
from iceshelf_capture.limits import DEFAULT_LIMITS, WorkerLimits
from iceshelf_capture.ocr_data import HOST_CONDITIONS
from iceshelf_capture.worker_protocol import (
    BatchVerification,
    Detail,
    InventoryResult,
    RecognitionEngines,
    WorkerFailure,
    WorkerRequest,
    WorkerSuccess,
)


def single_thread_environment() -> None:
    """Native runtimes (OpenBLAS, OpenMP in libtesseract) must not start threads: the strict
    seccomp filter denies thread creation. Call before any native library is loaded."""
    for variable in ("OMP_THREAD_LIMIT", "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS"):
        os.environ[variable] = "1"


def apply_limits(limits: WorkerLimits) -> None:
    for kind, soft, hard in (
        (resource.RLIMIT_CPU, limits.cpu_seconds_soft, limits.cpu_seconds_hard),
        (resource.RLIMIT_AS, limits.address_space_bytes, limits.address_space_bytes),
        (resource.RLIMIT_FSIZE, limits.file_size_bytes, limits.file_size_bytes),
        (resource.RLIMIT_NOFILE, limits.open_files, limits.open_files),
        (resource.RLIMIT_CORE, 0, 0),
    ):
        resource.setrlimit(kind, (soft, hard))


def _test_operation(request: WorkerRequest) -> None:
    """Fault injection is gated independently by the parent and the child."""
    operation = request.test_operation
    if operation == "sleep":
        time.sleep(3600)
    elif operation == "cpu":
        while True:
            pass
    elif operation == "allocate":
        bytearray(request.limits.address_space_bytes * 2)
    elif operation == "crash":
        os.kill(os.getpid(), signal.SIGABRT)
    elif operation in ("flood_stdout", "flood_stderr"):
        fd = 1 if operation == "flood_stdout" else 2
        while True:
            os.write(fd, b"private-stderr-marker" * 1024)
    elif operation == "write_big":
        with open(request.input_path + ".big", "wb") as stream:
            while True:
                stream.write(b"x" * 65536)
    elif operation == "bad_response":
        os.write(1, b"{} trailing data")
        sys.exit(0)
    elif operation == "internal_error":
        raise RuntimeError("private-worker-marker")
    elif operation == "os_error":
        raise OSError(28, "private-worker-marker")


def main() -> None:
    # The initial read is capped even before a request's smaller cap is known.
    raw = sys.stdin.buffer.read(DEFAULT_LIMITS.request_bytes + 1)
    try:
        if len(raw) > DEFAULT_LIMITS.request_bytes:
            raise ValueError
        request = WorkerRequest.model_validate_json(raw)
        if len(raw) > request.limits.request_bytes:
            raise ValueError
    except (ValueError, TypeError):
        _emit(WorkerFailure(code="WORKER_PROTOCOL"))
        return
    try:
        single_thread_environment()
        apply_limits(request.limits)
        if request.mode == "strict":
            from iceshelf_capture.seccomp_linux import install_filter

            install_filter()
        if request.test_operation is not None:
            if os.environ.get("ICESHELF_CAPTURE_WORKER_TESTS") != "1":
                _emit(WorkerFailure(code="WORKER_PROTOCOL"))
                return
            _test_operation(request)
        if request.operation == "readiness":
            # Before the shared native imports: the probe loads each engine itself, so a
            # broken engine is reported as that engine, not as a crash of the worker.
            from iceshelf_capture import native_readiness

            _emit(WorkerSuccess(result=native_readiness.probe(request)))
            return
        # Do not move these imports above limits/filter installation.
        import pikepdf

        from iceshelf_capture import native_ops

        try:
            if request.operation.startswith("textlayer_"):
                from iceshelf_capture import native_textlayer
                from iceshelf_capture.native_textlayer_state import inventory_state

                result = (
                    inventory_state(request)
                    if request.operation == "textlayer_state"
                    else native_textlayer.font_info()
                    if request.operation == "textlayer_font"
                    else native_textlayer.probe_text(request)
                    if request.operation == "textlayer_text"
                    else native_textlayer.transform(request)
                    if request.operation == "textlayer_transform"
                    else native_textlayer.verify(request)
                )
                _emit(WorkerSuccess(result=result))
                return
            if request.operation in ("deskew_check", "deskew_verify", "deskew_provenance"):
                from iceshelf_capture import native_deskew

                result = (
                    native_deskew.check(request)
                    if request.operation == "deskew_check"
                    else native_deskew.provenance(request)
                    if request.operation == "deskew_provenance"
                    else native_deskew.verify(request)
                )
                _emit(WorkerSuccess(result=result))
                return
            if request.operation == "ocr_info":
                from iceshelf_capture.native_raster import pdfium_engine
                from iceshelf_capture.native_tesseract import Tesseract

                engine = (
                    Tesseract(request.profile.ocr.languages, orientation=True)
                    if request.profile.geometry and request.profile.geometry.orientation
                    else Tesseract(request.profile.ocr.languages)
                )
                try:
                    _emit(
                        WorkerSuccess(
                            result=RecognitionEngines(ocr=engine.engine, renderer=pdfium_engine())
                        )
                    )
                finally:
                    engine.close()
                return
            if request.operation == "render_page_image":
                from iceshelf_capture import native_page_image

                _emit(WorkerSuccess(result=native_page_image.render(request)))
                return
            if request.operation == "page_ink":
                from iceshelf_capture import native_ink

                _emit(WorkerSuccess(result=native_ink.measure(request)))
                return
            if request.operation == "recognize":
                from iceshelf_capture import native_recognition

                _emit(WorkerSuccess(result=native_recognition.recognize(request)))
                return
            result = (
                native_ops.transform_batch(request)
                if request.operation == "transform_batch"
                else native_ops.transform(request)
                if request.operation == "transform"
                else BatchVerification(
                    outputs=tuple(
                        native_ops.inventory(path, verify_limit=request.limits.file_size_bytes)
                        for path in request.input_paths
                    )
                )
                if request.operation == "verify_batch"
                else native_ops.inventory(
                    request.input_path,
                    verify_limit=request.limits.file_size_bytes
                    if request.operation == "verify"
                    else None,
                )
            )
        except (pikepdf.PdfError, pikepdf.PasswordError):
            _emit(WorkerFailure(code="INPUT_REJECTED"))
            return
        if isinstance(result, InventoryResult):
            _emit(
                WorkerSuccess(
                    result=result.inventory,
                    page_digests=result.page_digests,
                    features=result.features,
                    catalog_settings_digest=result.catalog_settings_digest,
                    geometry=result.geometry,
                    page_links=result.page_links,
                    annotation_references=result.annotation_references,
                    annotation_strays=result.annotation_strays,
                    has_info=result.has_info,
                    form=result.form,
                    form_strays=result.form_strays,
                    form_digest=result.form_digest,
                    optional_content=result.optional_content,
                    optional_content_digest=result.optional_content_digest,
                    outline=result.outline,
                    outline_digest=result.outline_digest,
                    engine_versions=result.engine_versions,
                )
            )
        else:
            _emit(WorkerSuccess(result=result))
        if request.test_operation == "exit_after_ok":
            sys.exit(7)
    except IsolationError as exc:
        _emit(WorkerFailure(code=exc.code, check=exc.context.get("check")))
    except CaptureError as exc:
        _emit(rejection(exc))
    except MemoryError:
        _emit(WorkerFailure(code="RESOURCE_LIMIT"))
    except OSError as exc:
        import errno

        if exc.errno == errno.EFBIG:
            _emit(WorkerFailure(code="RESOURCE_LIMIT"))
        else:
            _emit(WorkerFailure(code="WORKER_CRASH", failure="os_error"))
    except Exception:
        # The worker ran and failed in its own code or a dependency (#185), unlike a signal
        # death that the parent sees. Only this fixed kind crosses the boundary, no text.
        _emit(WorkerFailure(code="WORKER_CRASH", failure="internal_error"))


def rejection(error: CaptureError) -> WorkerFailure:
    """The document is at fault, unless the message names a condition of the host."""
    detail = str(error) if str(error) in get_args(Detail) else None
    code = "OCR_UNAVAILABLE" if detail in HOST_CONDITIONS else "INPUT_REJECTED"
    return WorkerFailure(code=code, detail=detail)


def _emit(response: WorkerSuccess | WorkerFailure) -> None:
    sys.stdout.write(response.model_dump_json() + "\n")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
