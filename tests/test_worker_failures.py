"""Real child failures exercise the production launcher and Apply success gate."""

import os
import subprocess
import time
import zlib
from dataclasses import replace

import pytest

from iceshelf_capture import execution, limits, worker_runner
from iceshelf_capture.core import apply_plan, create_plan
from iceshelf_capture.diagnostics import error_report
from iceshelf_capture.errors import IsolationError
from iceshelf_capture.worker_protocol import WorkerRequest
from iceshelf_capture.worker_runner import inventory_snapshot_result


def _xref_pdf(stream: bytes) -> bytes:
    """Minimal valid one-page PDF whose page content is the given stream bytes."""
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 10 10] /Contents 4 0 R >>",
        b"<< /Length "
        + str(len(stream)).encode()
        + b" /Filter /FlateDecode >>\nstream\n"
        + stream
        + b"\nendstream",
    ]
    data = bytearray(b"%PDF-1.7\n")
    offsets = []
    for number, obj in enumerate(objects, 1):
        offsets.append(len(data))
        data.extend(f"{number} 0 obj\n".encode() + obj + b"\nendobj\n")
    xref = len(data)
    data.extend(b"xref\n0 5\n0000000000 65535 f \n")
    for offset in offsets:
        data.extend(f"{offset:010} 00000 n \n".encode())
    data.extend(f"trailer\n<< /Size 5 /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return bytes(data)


def flate_stream_pdf(decoded_mib: int) -> bytes:
    """One-page PDF whose Flate content stream decodes to decoded_mib MiB.

    The parent compresses incrementally, so building the input never allocates
    the decoded size. The compressed size stays well below the request cap.
    """
    compressor = zlib.compressobj(9)
    chunk = b" " * (1024 * 1024)
    encoded = b"".join(compressor.compress(chunk) for _ in range(decoded_mib)) + compressor.flush()
    return _xref_pdf(encoded)


@pytest.mark.parametrize(
    ("operation", "code"),
    [
        ("sleep", "WORKER_TIMEOUT"),
        ("cpu", "RESOURCE_LIMIT"),
        ("allocate", "RESOURCE_LIMIT"),
        ("crash", "WORKER_CRASH"),
        ("flood_stdout", "WORKER_PROTOCOL"),
        ("flood_stderr", "WORKER_PROTOCOL"),
        ("write_big", "RESOURCE_LIMIT"),
        ("bad_response", "WORKER_PROTOCOL"),
        ("exit_after_ok", "WORKER_CRASH"),
    ],
)
def test_failure_never_completes_or_leaves_processes(
    source, tmp_path, monkeypatch, operation, code
):
    plan = create_plan(source, ((2, 90),), isolation="limits-only")
    original = source.read_bytes()
    children = []
    real_popen = subprocess.Popen
    real_run = worker_runner.run_worker
    settings = replace(
        limits.DEFAULT_LIMITS,
        cpu_seconds_soft=1,
        cpu_seconds_hard=2,
        wall_seconds_per_child=0.6 if operation == "sleep" else 5.0,
        address_space_bytes=256 * 1024 * 1024,
        file_size_bytes=1024 * 1024,
        response_bytes=32768,
        stderr_bytes=1024,
    )

    def record(*args, **kwargs):
        child = real_popen(*args, **kwargs)
        children.append(child)
        return child

    def inject(request, **kwargs):
        request = request.model_copy(update={"test_operation": operation})
        return real_run(request, mode="limits-only", limits=settings, allow_test_operations=True)

    monkeypatch.setattr(worker_runner.subprocess, "Popen", record)
    monkeypatch.setattr(execution, "run_worker", inject)
    output = tmp_path / "out"
    with pytest.raises(IsolationError) as caught:
        apply_plan(plan, source, output, isolation="limits-only")
    assert caught.value.code == code
    assert str(tmp_path) not in str(caught.value)
    assert "private-stderr-marker" not in str(caught.value)
    assert not (output / "COMPLETE").exists()
    assert source.read_bytes() == original
    assert children
    for child in children:
        assert child.returncode is not None
        with pytest.raises(ProcessLookupError):
            os.killpg(child.pid, 0)


@pytest.mark.parametrize("mode", ["strict", "limits-only"])
def test_a_worker_output_check_reaches_the_parent_with_its_name(source, mode):
    """The worker's OUTPUT_INVALID names the same check as the same code in-process (#207)."""
    from iceshelf_capture import native_ops

    data = source.read_bytes()
    settings = replace(limits.DEFAULT_LIMITS, file_size_bytes=len(data) - 1)
    with pytest.raises(IsolationError) as worker:
        inventory_snapshot_result(data, mode=mode, limits=settings, operation="verify")
    with pytest.raises(IsolationError) as local:
        native_ops.inventory(str(source), verify_limit=len(data) - 1)
    for caught in (worker.value, local.value):
        assert (caught.code, dict(caught.context)) == ("OUTPUT_INVALID", {"check": "output_size"})
        assert caught.detail is None and str(source.parent) not in str(caught)
    assert error_report(worker.value) == error_report(local.value)


def test_native_allocation_failure_is_documented_as_input_rejected():
    """Documented limitation for #97: a native allocation failure (qpdf Flate decode
    hitting RLIMIT_AS) is currently reported as INPUT_REJECTED, not RESOURCE_LIMIT.

    pikepdf 10.17 and 10.18.2 deliver it as DataDecodingError - the same type as any damaged
    stream - with no distinguishing attribute, errno or error code; only the message
    text ends in library-generated "std::bad_alloc" next to input-derived wording,
    and pikepdf's own C++ translator classifies these errors by regex on that text
    (nothing in the Python layer is supposed to match it). No reliable worker-side
    signal exists yet, so this pins the current classification. An owner decision on
    #97 (e.g. a decoded-size budget) may flip this expectation together with a
    classifier; the bomb is bounded: 1024 MiB decoded against a 512 MiB cap.
    """
    settings = replace(limits.DEFAULT_LIMITS, address_space_bytes=512 * 1024 * 1024)
    with pytest.raises(IsolationError) as caught:
        inventory_snapshot_result(flate_stream_pdf(1024), mode="limits-only", limits=settings)
    assert caught.value.code == "INPUT_REJECTED"


def test_planted_bad_alloc_bytes_stay_input_rejected_and_sanitized():
    """Planted b"std::bad_alloc" stream bytes stay INPUT_REJECTED and never surface (#97).

    zlib does not echo the damaged bytes, so this does not prove that a naive
    message-substring classifier would fail; it pins the rejection code and the
    fixed public message. A future classifier needs its own spoofing regression in
    which the native message demonstrably contains the planted text.
    """
    compressor = zlib.compressobj(9)
    payload = compressor.compress(b"A" * 1024)
    corrupt = payload[:6] + b"\x00std::bad_alloc\x00" + payload[6:]
    with pytest.raises(IsolationError) as caught:
        inventory_snapshot_result(_xref_pdf(corrupt), mode="limits-only")
    assert caught.value.code == "INPUT_REJECTED"
    assert "std::bad_alloc" not in str(caught.value)


def test_small_decoded_stream_inventories_under_reduced_limit():
    """The same construction with a small decoded stream inventories normally.

    Bounded harness check for the two cases above: the reduced address-space cap
    is large enough for the worker's own imports, so a 1 MiB decode succeeds.
    """
    settings = replace(limits.DEFAULT_LIMITS, address_space_bytes=512 * 1024 * 1024)
    result = inventory_snapshot_result(flate_stream_pdf(1), mode="limits-only", limits=settings)
    assert len(result.inventory.pages) == 1


def test_test_operations_are_denied_in_production(source):
    request = WorkerRequest(operation="inventory", input_path=str(source), test_operation="sleep")
    with pytest.raises(IsolationError, match="WORKER_PROTOCOL"):
        worker_runner.run_worker(request, mode="limits-only", limits=limits.DEFAULT_LIMITS)


def test_no_worker_starts_after_the_callers_deadline(source, monkeypatch):
    launched, real_popen = [], subprocess.Popen

    def record(*args, **kwargs):
        launched.append(args)
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(worker_runner.subprocess, "Popen", record)
    request = WorkerRequest(operation="inventory", input_path=str(source))
    with pytest.raises(IsolationError, match="WORKER_TIMEOUT"):
        worker_runner.run_worker(
            request, mode="limits-only", limits=limits.DEFAULT_LIMITS, deadline=time.monotonic()
        )
    assert launched == []


def test_the_callers_deadline_stops_a_worker_before_its_own_budget(source, monkeypatch):
    children, real_popen = [], subprocess.Popen

    def record(*args, **kwargs):
        child = real_popen(*args, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(worker_runner.subprocess, "Popen", record)
    request = WorkerRequest(operation="inventory", input_path=str(source), test_operation="sleep")
    started = time.monotonic()
    with pytest.raises(IsolationError, match="WORKER_TIMEOUT"):
        worker_runner.run_worker(
            request,
            mode="limits-only",
            limits=limits.DEFAULT_LIMITS,  # 60 s of its own
            allow_test_operations=True,
            deadline=started + 0.5,
        )
    assert time.monotonic() - started < 10
    assert children
    for child in children:
        assert child.returncode is not None
        with pytest.raises(ProcessLookupError):
            os.killpg(child.pid, 0)


def test_staging_permissions_and_cleanup():
    with worker_runner.staged_job(b"snapshot") as (source, output):
        root = source.parent
        assert root.stat().st_mode & 0o777 == 0o700
        assert source.read_bytes() == b"snapshot"
        assert output.read_bytes() == b""
    assert not root.exists()


def test_input_rejected_is_sanitized(tmp_path, monkeypatch):
    source = tmp_path / "private.pdf"
    source.write_bytes(b"malformed private-stderr-marker")
    original = source.read_bytes()
    children = []
    real = subprocess.Popen

    def record(*args, **kwargs):
        child = real(*args, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(worker_runner.subprocess, "Popen", record)
    with pytest.raises(IsolationError) as caught:
        create_plan(source, ((1, 90),), isolation="limits-only")
    assert caught.value.code == "INPUT_REJECTED"
    assert str(tmp_path) not in str(caught.value)
    assert "private-stderr-marker" not in str(caught.value)
    assert source.read_bytes() == original
    assert not (tmp_path / "COMPLETE").exists()
    for child in children:
        with pytest.raises(ProcessLookupError):
            os.killpg(child.pid, 0)
