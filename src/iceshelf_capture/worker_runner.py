"""Parent-only staging, bounded pipe supervision, and process-group cleanup."""

import json
import os
import selectors
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

from pydantic import ValidationError

from iceshelf_capture import isolation_linux
from iceshelf_capture.annotation_planning import require_annotation_evidence
from iceshelf_capture.errors import WORKER_FAILURES, IsolationError, output_invalid
from iceshelf_capture.limits import DEFAULT_LIMITS, IsolationMode, WorkerLimits
from iceshelf_capture.models import Inventory
from iceshelf_capture.models_blank import InkSet
from iceshelf_capture.models_observation import Engine, ObservationSet
from iceshelf_capture.models_readiness import ReadinessProbe
from iceshelf_capture.publication import sha256
from iceshelf_capture.worker_protocol import (
    BatchVerification,
    DeskewBatchResult,
    EngineVersions,
    InventoryResult,
    PageImage,
    RecognitionEngines,
    TransformResult,
    WorkerRequest,
    WorkerResponse,
    WorkerSuccess,
    response_adapter,
)


@contextmanager
def staged_job(data: bytes) -> Iterator[tuple[Path, Path]]:
    with tempfile.TemporaryDirectory(prefix="iceshelf-capture-") as directory:
        root = Path(directory)
        root.chmod(0o700)
        source, output = root / "input.pdf", root / "output.pdf"
        source.write_bytes(data)
        output.touch(mode=0o600, exist_ok=False)
        yield source, output


@contextmanager
def staged_batch_job(
    snapshots: Sequence[bytes], output_count: int
) -> Iterator[tuple[tuple[Path, ...], tuple[Path, ...]]]:
    with tempfile.TemporaryDirectory(prefix="iceshelf-capture-batch-") as directory:
        root = Path(directory)
        root.chmod(0o700)
        sources = tuple(root / f"input-{k}.pdf" for k in range(1, len(snapshots) + 1))
        outputs = tuple(root / f"output-{j}.pdf" for j in range(1, output_count + 1))
        for path, data in zip(sources, snapshots, strict=True):
            path.write_bytes(data)
        for path in outputs:
            path.touch(mode=0o600, exist_ok=False)
        yield sources, outputs


def inventory_snapshot(
    data: bytes,
    *,
    mode: IsolationMode,
    limits: WorkerLimits = DEFAULT_LIMITS,
    operation: str = "inventory",
) -> Inventory:
    return inventory_snapshot_result(data, mode=mode, limits=limits, operation=operation).inventory


def inventory_snapshot_result(
    data: bytes,
    *,
    mode: IsolationMode,
    limits: WorkerLimits = DEFAULT_LIMITS,
    operation: str = "inventory",
    check: Callable[[], None] = lambda: None,
) -> InventoryResult:
    with staged_job(data) as (source, _):
        response = run_worker(
            WorkerRequest(operation=operation, input_path=str(source)),
            mode=mode,
            limits=limits,
            check=check,
        )
    assert isinstance(response, WorkerSuccess) and isinstance(response.result, Inventory)
    inventory = response.result
    if (
        inventory.source.sha256 != sha256(data)
        or inventory.source.size_bytes != len(data)
        or inventory.source.page_count != len(inventory.pages)
        or len(response.page_digests) != len(inventory.pages)
        or (operation == "inventory" and response.features is None)
        or (response.features is not None and response.features.source != inventory.source)
    ):
        raise IsolationError("WORKER_PROTOCOL")
    result = InventoryResult(
        inventory=inventory,
        page_digests=response.page_digests,
        features=response.features,
        catalog_settings_digest=response.catalog_settings_digest,
        geometry=response.geometry,
        page_links=response.page_links,
        annotation_references=response.annotation_references,
        annotation_strays=response.annotation_strays,
        has_info=response.has_info,
        form=response.form,
        form_strays=response.form_strays,
        form_digest=response.form_digest,
        optional_content=response.optional_content,
        optional_content_digest=response.optional_content_digest,
        outline=response.outline,
        outline_digest=response.outline_digest,
        engine_versions=response.engine_versions,
    )
    if operation == "inventory":
        require_annotation_evidence(result)
    return result


def run_worker(
    request: WorkerRequest,
    *,
    mode: IsolationMode,
    limits: WorkerLimits,
    allow_test_operations: bool = False,
    deadline: float | None = None,
    check: Callable[[], None] = lambda: None,
) -> WorkerResponse:
    # ``check`` is called while the child runs; what it raises ends the child's process group.
    # A caller's absolute ``time.monotonic()`` deadline caps the child's own wall budget: no
    # child starts after it, and the child's process group is stopped at it.
    own = time.monotonic() + limits.wall_seconds_per_child
    deadline = own if deadline is None else min(own, deadline)
    if request.test_operation is not None and not allow_test_operations:
        raise IsolationError("WORKER_PROTOCOL")
    argv = [sys.executable, "-I", "-B", "-m", "iceshelf_capture._worker"]
    values = {"mode": mode, "limits": limits}
    if mode == "strict":
        isolation_linux.probe()
        if request.operation in ("transform_batch", "deskew_check"):
            inputs = tuple(f"/job/input-{k}.pdf" for k in range(1, len(request.input_paths) + 1))
            outputs = tuple(f"/job/output-{j}.pdf" for j in range(1, len(request.output_paths) + 1))
            read_only = dict(zip(map(Path, request.input_paths), inputs, strict=True))
            writable = dict(zip(map(Path, request.output_paths), outputs, strict=True))
            values.update(input_path=inputs[0], input_paths=inputs, output_paths=outputs)
        elif request.operation in (
            "verify_batch",
            "textlayer_verify",
            "deskew_verify",
            "deskew_provenance",
        ):
            inputs = tuple(f"/job/input-{k}.pdf" for k in range(1, len(request.input_paths) + 1))
            read_only = dict(zip(map(Path, request.input_paths), inputs, strict=True))
            writable = {}
            values.update(input_path=inputs[0], input_paths=inputs)
        else:
            read_only = {Path(request.input_path): "/job/input.pdf"}
            writable = {}
            values["input_path"] = "/job/input.pdf"
            if request.output_path is not None:
                writable[Path(request.output_path)] = "/job/output.pdf"
                values["output_path"] = "/job/output.pdf"
        argv = isolation_linux.sandbox_command(
            argv, read_only_files=read_only, writable_files=writable
        )
    # Revalidate copies, including callers' model_copy updates.
    try:
        request = WorkerRequest.model_validate_json(
            WorkerRequest.model_validate({**request.model_dump(), **values}).model_dump_json()
        )
    except ValidationError:
        raise IsolationError("WORKER_PROTOCOL") from None
    payload = request.model_dump_json().encode()
    if len(payload) > min(limits.request_bytes, DEFAULT_LIMITS.request_bytes):
        raise IsolationError("WORKER_PROTOCOL")
    environment = {"LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1", "PATH": "/usr/bin:/bin"}
    if allow_test_operations:
        environment["ICESHELF_CAPTURE_WORKER_TESTS"] = "1"
    if time.monotonic() >= deadline:
        raise IsolationError("WORKER_TIMEOUT")
    try:
        process = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=environment,
            close_fds=True,
            start_new_session=True,
        )
    except OSError:
        raise IsolationError("WORKER_CRASH") from None
    with process as child:
        try:
            raw = _exchange(child, payload, limits, deadline, check)
            # Observe exit without reaping, keeping the PID reserved until group cleanup.
            while os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is None:
                check()
                if time.monotonic() >= deadline:
                    raise IsolationError("WORKER_TIMEOUT")
                time.sleep(min(0.01, max(0, deadline - time.monotonic())))
        finally:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.wait()
        return _classify(raw, child.returncode, request)


def _exchange(
    child: subprocess.Popen,
    payload: bytes,
    limits: WorkerLimits,
    deadline: float,
    check: Callable[[], None],
) -> bytes:
    output = bytearray()
    stderr_count = 0
    pending = memoryview(payload)
    with selectors.DefaultSelector() as selector:
        for stream, event in (
            (child.stdin, selectors.EVENT_WRITE),
            (child.stdout, selectors.EVENT_READ),
            (child.stderr, selectors.EVENT_READ),
        ):
            os.set_blocking(stream.fileno(), False)
            selector.register(stream, event)
        while selector.get_map():
            check()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise IsolationError("WORKER_TIMEOUT")
            for key, _ in selector.select(min(remaining, 0.05)):
                stream = key.fileobj
                if stream is child.stdin:
                    try:
                        written = os.write(stream.fileno(), pending[:65536])
                        pending = pending[written:]
                    except BrokenPipeError:
                        pending = pending[:0]
                    if not pending:
                        selector.unregister(stream)
                        stream.close()
                    continue
                chunk = os.read(stream.fileno(), 65536)
                if not chunk:
                    selector.unregister(stream)
                    continue
                if stream is child.stdout:
                    if len(output) + len(chunk) > min(
                        limits.response_bytes, DEFAULT_LIMITS.response_bytes
                    ):
                        raise IsolationError("WORKER_PROTOCOL")
                    output.extend(chunk)
                else:
                    stderr_count += len(chunk)
                    if stderr_count > min(limits.stderr_bytes, DEFAULT_LIMITS.stderr_bytes):
                        raise IsolationError("WORKER_PROTOCOL")
    return bytes(output)


def _classify(raw: bytes, returncode: int, request: WorkerRequest) -> WorkerResponse:
    if request.mode == "strict" and returncode > 128:
        # bubblewrap does not re-raise the signal that stopped the worker; it exits with
        # 128 + signal (152 for SIGXCPU). The worker never exits with such a status by itself.
        returncode = 128 - returncode
    if returncode in (-signal.SIGXCPU, -signal.SIGXFSZ):
        raise IsolationError("RESOURCE_LIMIT")
    if returncode < 0:
        raise IsolationError("WORKER_CRASH")
    try:
        # Literal[True/False] alone also accepts numeric 1/0 in Pydantic.
        header = json.loads(raw)
        if not isinstance(header, dict) or type(header.get("ok")) is not bool:
            raise ValueError
        response = response_adapter.validate_json(raw)
    except (ValueError, RecursionError):
        raise IsolationError("WORKER_CRASH" if returncode else "WORKER_PROTOCOL") from None
    if isinstance(response, WorkerSuccess):
        if returncode:
            raise IsolationError("WORKER_CRASH")
        expected = (
            TransformResult
            if request.operation in ("transform", "transform_batch")
            else RecognitionEngines
            if request.operation == "ocr_info"
            else Engine
            if request.operation in ("textlayer_font", "textlayer_state", "textlayer_text")
            else PageImage
            if request.operation == "render_page_image"
            else ObservationSet
            if request.operation == "recognize"
            else InkSet
            if request.operation == "page_ink"
            else DeskewBatchResult
            if request.operation == "deskew_check"
            else EngineVersions
            if request.operation
            in (
                "transform",
                "transform_batch",
                "textlayer_transform",
                "textlayer_verify",
                "deskew_verify",
                "deskew_provenance",
            )
            else BatchVerification
            if request.operation == "verify_batch"
            else ReadinessProbe
            if request.operation == "readiness"
            else Inventory
        )
        if not isinstance(response.result, expected):
            raise IsolationError("WORKER_PROTOCOL")
    else:
        if response.failure is not None:
            raise IsolationError(
                response.code,
                WORKER_FAILURES[response.failure],
                context={"worker": response.failure},
            )
        if response.check is not None:
            raise output_invalid(response.check)
        raise IsolationError(response.code, response.detail)
    return response
