"""Wire validation and strict-mode wiring without the pending sandbox implementation."""

import json
import subprocess
import sys
from dataclasses import replace

import pytest
from pydantic import ValidationError

from iceshelf_capture import batch_compose, isolation_linux, limits, worker_runner
from iceshelf_capture.core import inspect_pdf
from iceshelf_capture.diagnostics import error_report
from iceshelf_capture.errors import OUTPUT_CHECKS, IsolationError, output_invalid
from iceshelf_capture.worker_protocol import (
    WorkerFailure,
    WorkerRequest,
    WorkerSuccess,
    response_adapter,
)


def test_parent_imports_no_pikepdf():
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-c",
            "import sys; import iceshelf_capture.core; import iceshelf_capture.cli; "
            "import iceshelf_capture.recognition; "
            "assert not {'pikepdf', 'pypdfium2', 'zxingcpp', 'PIL'} & set(sys.modules)",
        ],
        check=True,
    )


@pytest.mark.parametrize("change", [{"extra": 1}, {"operation": "sleep"}, {"input_path": 1}])
def test_strict_request(change):
    value = {"operation": "inventory", "input_path": "/input.pdf", **change}
    with pytest.raises(ValidationError):
        WorkerRequest.model_validate_json(json.dumps(value))


def test_deskew_check_validates_the_fit_floor_on_the_wire(source):
    inventory = inspect_pdf(source)
    layout = batch_compose.parse_layout(
        b'{"schema_version":"layout/2","outputs":[{"pages":["1:1~2.2","1:2","1:3"]}]}'
    )
    request = WorkerRequest(
        operation="deskew_check",
        input_path=str(source),
        input_paths=(str(source),),
        expected_inventories=(inventory,),
        batch_plan=batch_compose._plan_from_inventories([inventory], layout),
        fit_scale=True,
        min_fit_scale=0.90,
    )
    wire = request.model_dump(mode="json")
    assert WorkerRequest.model_validate_json(json.dumps(wire)) == request
    for floor in (0.8999, 1.0001, 0.95555):
        with pytest.raises(ValidationError, match="Invalid deskew fit floor"):
            WorkerRequest.model_validate_json(json.dumps({**wire, "min_fit_scale": floor}))
    # Apply checks the bound scale and cannot supply its own floor.
    with pytest.raises(ValidationError, match="Invalid deskew fit floor"):
        WorkerRequest.model_validate_json(json.dumps({**wire, "fit_scale": False}))


@pytest.mark.parametrize("detail", ["/private/path", "raw exception text", "stderr"])
def test_arbitrary_detail_is_rejected(detail):
    with pytest.raises(ValidationError):
        response_adapter.validate_json(
            json.dumps({"ok": False, "code": "INPUT_REJECTED", "detail": detail})
        )


@pytest.mark.parametrize(
    "failure",
    [
        {"code": "OUTPUT_INVALID"},
        {"code": "OUTPUT_INVALID", "check": "/private/path/source.pdf"},
        {"code": "OUTPUT_INVALID", "check": "Text missing on page 3"},
        {"code": "OUTPUT_INVALID", "check": "OUTPUT_SIZE"},
        {"code": "OUTPUT_INVALID", "check": ["output_size"]},
        {"code": "OUTPUT_INVALID", "check": "output_size", "detail": "OCR recognition failed."},
        {"code": "OUTPUT_INVALID", "check": "output_size", "failure": "internal_error"},
        {"code": "WORKER_CRASH", "check": "output_size"},
        {"code": "INPUT_REJECTED", "check": "output_size"},
        {"code": "RESOURCE_LIMIT", "check": "raster_size"},
    ],
)
def test_only_output_failures_name_a_check_and_only_from_the_vocabulary(failure):
    """Fail closed: parent and worker ship together, so anything else is a protocol error."""
    raw = json.dumps({"ok": False, **failure}).encode()
    with pytest.raises(ValidationError):
        response_adapter.validate_json(raw)
    with pytest.raises(IsolationError) as caught:
        worker_runner._classify(raw, 0, WorkerRequest(operation="verify", input_path="unused"))
    assert (caught.value.code, dict(caught.value.context)) == ("WORKER_PROTOCOL", {})


@pytest.mark.parametrize("check", sorted(OUTPUT_CHECKS))
def test_every_output_check_crosses_the_boundary_unchanged(check):
    raw = WorkerFailure(code="OUTPUT_INVALID", check=check).model_dump_json().encode()
    with pytest.raises(IsolationError) as caught:
        worker_runner._classify(raw, 0, WorkerRequest(operation="verify", input_path="unused"))
    assert (caught.value.code, dict(caught.value.context)) == ("OUTPUT_INVALID", {"check": check})
    assert error_report(caught.value) == error_report(output_invalid(check))


@pytest.mark.parametrize("ok", [0, 1, "true", "false"])
def test_response_requires_exact_json_boolean(ok):
    with pytest.raises(IsolationError, match="WORKER_PROTOCOL"):
        worker_runner._classify(
            json.dumps({"ok": ok, "code": "INPUT_REJECTED"}).encode(),
            0,
            WorkerRequest(operation="inventory", input_path="unused"),
        )


def test_nonfinite_limits_are_rejected(source):
    value = WorkerRequest(operation="inventory", input_path=str(source)).model_dump(mode="json")
    value["limits"]["wall_seconds_per_child"] = float("nan")
    with pytest.raises(ValidationError):
        WorkerRequest.model_validate_json(json.dumps(value))


def test_trailing_response_rejected(source):
    inventory = inspect_pdf(source)
    raw = WorkerSuccess(result=inventory).model_dump_json().encode() + b" {}"
    with pytest.raises(IsolationError, match="WORKER_PROTOCOL"):
        worker_runner._classify(
            raw, 0, WorkerRequest(operation="inventory", input_path=str(source))
        )


def test_strict_launcher_wiring(source, tmp_path, monkeypatch):
    inventory = inspect_pdf(source)
    output = tmp_path / "output.pdf"
    output.touch()
    calls = []
    real_popen = subprocess.Popen

    def probe():
        calls.append("probe")

    def sandbox(argv, *, read_only_files, writable_files):
        calls.append("sandbox")
        assert argv == [sys.executable, "-I", "-B", "-m", "iceshelf_capture._worker"]
        assert read_only_files == {source: "/job/input.pdf"}
        assert writable_files == {}
        code = (
            "import json,sys; r=json.load(sys.stdin); "
            "assert r['input_path']=='/job/input.pdf'; assert r['mode']=='strict'; "
            "print(" + repr(WorkerSuccess(result=inventory).model_dump_json()) + ")"
        )
        return [sys.executable, "-I", "-B", "-c", code]

    def launch(argv, **kwargs):
        assert kwargs["close_fds"] is True
        assert kwargs["start_new_session"] is True
        assert "shell" not in kwargs and "preexec_fn" not in kwargs
        assert kwargs["env"] == {
            "LANG": "C.UTF-8",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PATH": "/usr/bin:/bin",
        }
        return real_popen(argv, **kwargs)

    monkeypatch.setattr(isolation_linux, "probe", probe)
    monkeypatch.setattr(isolation_linux, "sandbox_command", sandbox)
    monkeypatch.setattr(worker_runner.subprocess, "Popen", launch)
    response = worker_runner.run_worker(
        WorkerRequest(operation="inventory", input_path=str(source)),
        mode="strict",
        limits=limits.DEFAULT_LIMITS,
    )
    assert response.result == inventory
    assert calls == ["probe", "sandbox"]


def test_strict_transform_binds(source, tmp_path, monkeypatch):
    from iceshelf_capture.core import create_plan

    inventory = inspect_pdf(source)
    plan = create_plan(source, ((2, 90),))
    output = tmp_path / "output.pdf"
    output.touch()
    monkeypatch.setattr(isolation_linux, "probe", lambda: None)

    def sandbox(argv, *, read_only_files, writable_files):
        assert read_only_files == {source: "/job/input.pdf"}
        assert writable_files == {output: "/job/output.pdf"}
        code = (
            "import json,sys; r=json.load(sys.stdin); "
            "assert r['output_path']=='/job/output.pdf'; "
            "print(json.dumps({'ok':True,'result':{'engine_versions':{'pikepdf':'fake','qpdf':'fake'},'removed':[]}}))"
        )
        return [sys.executable, "-I", "-B", "-c", code]

    monkeypatch.setattr(isolation_linux, "sandbox_command", sandbox)
    worker_runner.run_worker(
        WorkerRequest(
            operation="transform",
            input_path=str(source),
            output_path=str(output),
            plan=plan,
            expected_inventory=inventory,
        ),
        mode="strict",
        limits=limits.DEFAULT_LIMITS,
    )


def test_child_limits_and_filter_precede_native_import(source):
    # A real child with an injected filter; no claim that seccomp itself is installed here.
    code = """
import sys
from iceshelf_capture import _worker, seccomp_linux
order = []
original = _worker.apply_limits
def apply(settings):
    assert 'pikepdf' not in sys.modules
    original(settings)
    order.append('limits')
def install():
    assert 'pikepdf' not in sys.modules
    assert order == ['limits']
    order.append('filter')
_worker.apply_limits = apply
seccomp_linux.install_filter = install
_worker.main()
assert order == ['limits', 'filter']
assert 'pikepdf' in sys.modules
"""
    request = WorkerRequest(operation="inventory", mode="strict", input_path=str(source))
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", code],
        input=request.model_dump_json(),
        capture_output=True,
        text=True,
        check=True,
    )
    assert response_adapter.validate_json(result.stdout).ok


def test_child_rejects_test_operation_without_environment_flag(source):
    request = WorkerRequest(
        operation="inventory", input_path=str(source), mode="limits-only", test_operation="sleep"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-m", "iceshelf_capture._worker"],
        input=request.model_dump_json(),
        capture_output=True,
        text=True,
        check=True,
        env={"LANG": "C.UTF-8", "PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1"},
    )
    assert response_adapter.validate_json(result.stdout).code == "WORKER_PROTOCOL"


def test_request_cap_is_checked_before_launch(source, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Must not launch")

    monkeypatch.setattr(worker_runner.subprocess, "Popen", forbidden)
    with pytest.raises(IsolationError, match="WORKER_PROTOCOL"):
        worker_runner.run_worker(
            WorkerRequest(operation="inventory", input_path=str(source)),
            mode="limits-only",
            limits=replace(limits.DEFAULT_LIMITS, request_bytes=1),
        )
