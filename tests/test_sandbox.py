"""Real namespace/filesystem tests; missing strict prerequisites fail in CI."""

import errno
import importlib.util
import os
import socket
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

import pytest

from iceshelf_capture import isolation_linux as isolation
from iceshelf_capture.diagnostics import error_report
from iceshelf_capture.errors import IsolationError


@pytest.fixture
def strict_host():
    try:
        isolation.probe()
    except IsolationError:
        if os.environ.get("CI") == "true":
            pytest.fail("Strict isolation prerequisites unavailable in CI")
        pytest.skip("Strict isolation requires working bubblewrap namespaces and libseccomp")


def run_sandbox(script, *, read_only_files=None, writable_files=None):
    return subprocess.run(
        isolation.sandbox_command(
            [sys.executable, "-I", "-B", "-c", script],
            read_only_files=read_only_files or {},
            writable_files=writable_files or {},
        ),
        capture_output=True,
        text=True,
        timeout=20,
    )


def tmp_parent_walk(tmp_binds):
    return f"""
# Synthetic parents contain only the paths needed to reach read-only binds.
tmp = pathlib.Path('/tmp')
binds = [pathlib.Path(p) for p in {tmp_binds!r}]
if not binds:
    assert not tmp.exists()
else:
    pending = [tmp]
    while pending:
        parent = pending.pop()
        expected = {{p.relative_to(parent).parts[0] for p in binds if parent in p.parents}}
        assert {{p.name for p in parent.iterdir()}} == expected
        pending.extend(parent / name for name in expected if parent / name not in binds)
"""


def test_probe(strict_host):
    isolation.probe()


def test_command_remounts_private_dev_read_only(monkeypatch):
    """The private /dev tmpfs is a separate writable mount; --remount-ro / alone
    does not cover it (issue #103). Bind targets are always beneath /job, so no
    bind under /dev can be shadowed by the read-only remount."""
    monkeypatch.setattr(isolation, "_bwrap", lambda: "/fake/bwrap")
    flags = b"--cap-drop --disable-userns --assert-userns-disabled"
    monkeypatch.setattr(
        isolation.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0, flags),
    )
    isolation._supported_flags.cache_clear()
    try:
        command = isolation.sandbox_command([], read_only_files={}, writable_files={})
    finally:
        isolation._supported_flags.cache_clear()
    mounts = [
        index
        for index, flag in enumerate(command[:-1])
        if flag == "--dev" and command[index + 1] == "/dev"
    ]
    remounts = [
        index
        for index, flag in enumerate(command[:-1])
        if flag == "--remount-ro" and command[index + 1] == "/dev"
    ]
    assert len(mounts) == 1
    assert len(remounts) == 1
    assert remounts[0] > mounts[0]
    assert remounts[0] < command.index("--")


@pytest.fixture
def host_sentinels(tmp_path):
    repo = Path(__file__).resolve().parents[1]
    sentinel = tmp_path / "secret"
    sentinel.write_text("host-only")
    # A file, not the home directory itself: the sandbox binds the interpreter prefix, and a
    # checkout under $HOME makes bubblewrap create the empty parent directories, including
    # $HOME. The repository file proves the checkout stays hidden without writing to it.
    with (
        tempfile.NamedTemporaryFile(
            dir=Path.home(), prefix=".iceshelf-capture-sandbox-sentinel-"
        ) as home,
        tempfile.NamedTemporaryFile(
            dir="/tmp", prefix="iceshelf-capture-sandbox-sentinel-"
        ) as temp,
    ):
        paths = (sentinel, repo / "pyproject.toml", Path(home.name), Path(temp.name))
        assert all(path.is_file() for path in paths)
        yield paths


def test_namespace_boundary(strict_host, tmp_path, monkeypatch, host_sentinels):
    source = tmp_path / "input"
    source.write_text("original")
    output = tmp_path / "output"
    output.touch()
    monkeypatch.setenv("SANDBOX_FAKE_SECRET", "must-not-leak")
    pathname = str(tmp_path / "host.sock")
    abstract = "\u0000iceshelf-capture-" + uuid.uuid4().hex
    tmp_binds = tuple(str(p) for p in isolation.runtime_paths() if Path("/tmp") in p.parents)
    with (
        socket.socket() as listener,
        socket.socket(socket.AF_UNIX) as pathname_listener,
        socket.socket(socket.AF_UNIX) as abstract_listener,
    ):
        pathname_listener.bind(pathname)
        pathname_listener.listen()
        abstract_listener.bind(abstract)
        abstract_listener.listen()
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        result = run_sandbox(
            f"""
import ctypes, os, pathlib, socket
assert 'SANDBOX_FAKE_SECRET' not in os.environ
assert os.environ['LANG'] == 'C.UTF-8'
for host_path in {tuple(str(p) for p in host_sentinels)!r}:
    assert not pathlib.Path(host_path).exists(), host_path
status = pathlib.Path('/proc/self/status').read_text()
assert int(status.split('CapEff:')[1].split()[0], 16) == 0
lines = pathlib.Path('/proc/self/uid_map').read_text().splitlines()
mapping = [tuple(map(int, line.split())) for line in lines]
assert mapping and mapping != [(0, 0, 4294967295)]
libc = ctypes.CDLL(None, use_errno=True)
libc.unshare.argtypes = [ctypes.c_int]
libc.unshare.restype = ctypes.c_int
assert libc.unshare(0x10000000) == -1  # CLONE_NEWUSER, before any worker seccomp
{tmp_parent_walk(tmp_binds)}
try:
    (tmp / 'iceshelf-capture-write-probe').write_text('forbidden')
except OSError as error:
    assert error.errno in ({errno.EROFS}, {errno.EACCES}, {errno.EPERM}, {errno.ENOENT})
else:
    raise AssertionError('/tmp is writable')
assert not pathlib.Path('/run').exists()
assert not pathlib.Path('/var/run').exists()
assert not pathlib.Path('/proc/{os.getpid()}').exists()
assert pathlib.Path('/job/input').read_text() == 'original'
for path in ['/job/input', '/job/new', '/outside', '/usr/new']:
    try:
        pathlib.Path(path).write_text('forbidden')
    except OSError:
        pass
    else:
        raise AssertionError(path)
pathlib.Path('/job/output').write_text('result')
for host, port in [('127.0.0.1', {port}), ('1.1.1.1', 53)]:
    with socket.socket() as sock:
        sock.settimeout(1)
        try:
            sock.connect((host, port))
        except OSError:
            pass
        else:
            raise AssertionError('network accessible')
for address in [{pathname!r}, {abstract!r}]:
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(1)
        try:
            sock.connect(address)
        except OSError:
            pass
        else:
            raise AssertionError('host Unix socket accessible')
import iceshelf_capture, pydantic, pikepdf
print('ok')
""",
            read_only_files={source: "/job/input"},
            writable_files={output: "/job/output"},
        )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "ok\n"
    assert source.read_text() == "original"
    assert output.read_text() == "result"


@pytest.mark.parametrize("inside_tmp", [True, False], ids=["inside-tmp", "outside-tmp"])
def test_boundary_with_venv_inside_and_outside_tmp(strict_host, monkeypatch, inside_tmp):
    temp_root = Path("/tmp") if inside_tmp else Path.home().resolve()
    if not inside_tmp and (temp_root == Path("/tmp") or Path("/tmp") in temp_root.parents):
        temp_root = Path("/var/tmp")
    if not temp_root.is_dir() or not os.access(temp_root, os.W_OK):
        pytest.skip("No writable directory for the requested virtualenv location")
    with (
        tempfile.TemporaryDirectory(dir=temp_root, prefix="iceshelf-capture-venv-") as directory,
        tempfile.NamedTemporaryFile(dir="/tmp", prefix="iceshelf-capture-secret-") as marker,
        socket.socket() as listener,
    ):
        venv = Path(directory) / "venv"
        subprocess.run(
            [sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True, timeout=60
        )
        executable = venv / "bin" / "python"
        site_packages = next((venv / "lib").glob("python*/site-packages"))
        original_paths = isolation.runtime_paths()
        monkeypatch.setattr(
            isolation,
            "runtime_paths",
            lambda: (*original_paths, executable, venv / "pyvenv.cfg", site_packages),
        )
        tmp_binds = tuple(str(p) for p in isolation.runtime_paths() if Path("/tmp") in p.parents)
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        script = f"""
import errno, pathlib, socket
assert not pathlib.Path({marker.name!r}).exists()
{tmp_parent_walk(tmp_binds)}
try:
    pathlib.Path('/tmp/iceshelf-capture-write-probe').write_text('forbidden')
except OSError as error:
    assert error.errno in (errno.EROFS, errno.EACCES, errno.EPERM, errno.ENOENT)
else:
    raise AssertionError('/tmp is writable')
with socket.socket() as sock:
    sock.settimeout(1)
    try:
        sock.connect(('127.0.0.1', {port}))
    except OSError:
        pass
    else:
        raise AssertionError('host network accessible')
print('ok')
"""
        result = subprocess.run(
            isolation.sandbox_command(
                [str(executable), "-I", "-B", "-c", script],
                read_only_files={},
                writable_files={},
            ),
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout == "ok\n"


def test_strict_dev_has_no_writable_storage(strict_host, tmp_path):
    """Only declared output files are ordinary writable storage under the sandbox (issue #103).

    The probe is bounded: one small regular file per candidate directory, asserting
    the denial errno directly instead of relying on resource exhaustion.
    """
    output = tmp_path / "output"
    output.touch()
    result = run_sandbox(
        """
import errno, os
from dataclasses import replace
from iceshelf_capture._worker import apply_limits
from iceshelf_capture.limits import DEFAULT_LIMITS
from iceshelf_capture.seccomp_linux import install_filter

apply_limits(replace(DEFAULT_LIMITS, address_space_bytes=64 * 1024 * 1024,
                     file_size_bytes=1024 * 1024))
install_filter()
for directory in ('/dev', '/dev/shm', '/dev/pts'):
    if not os.path.isdir(directory):
        continue
    try:
        probe = os.path.join(directory, 'iceshelf-capture-audit-probe')
        with open(probe, 'xb', buffering=0) as stream:
            stream.write(b'x' * 4096)
    except OSError as error:
        assert error.errno in (errno.EROFS, errno.EACCES, errno.EPERM), (directory, error)
    else:
        raise AssertionError('created ordinary file under ' + directory)
with open('/dev/null', 'wb') as stream:
    stream.write(b'device control')
with open('/dev/zero', 'rb') as stream:
    assert stream.read(16) == bytes(16)
with open('/dev/urandom', 'rb') as stream:
    assert len(stream.read(16)) == 16
with open('/job/output', 'wb') as stream:
    stream.write(b'result')
print('ok')
""",
        writable_files={output: "/job/output"},
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "ok\n"
    assert output.read_bytes() == b"result"


@pytest.mark.parametrize("target", ["relative", "/outside", "/job/../outside", "/job"])
def test_invalid_target(tmp_path, target):
    source = tmp_path / "source"
    source.touch()
    with pytest.raises(ValueError):
        isolation.sandbox_command([], read_only_files={source: target}, writable_files={})


def test_duplicate_and_missing_sources(tmp_path):
    source = tmp_path / "source"
    source.touch()
    with pytest.raises(ValueError):
        isolation.sandbox_command(
            [], read_only_files={source: "/job/file"}, writable_files={source: "/job/file"}
        )
    for invalid in (tmp_path, tmp_path / "missing"):
        with pytest.raises(ValueError):
            isolation.sandbox_command(
                [], read_only_files={invalid: "/job/input"}, writable_files={}
            )


def test_missing_bwrap(monkeypatch):
    isolation._probe.cache_clear()
    monkeypatch.setattr(isolation.shutil, "which", lambda _: None)
    try:
        with pytest.raises(IsolationError, match="ISOLATION_UNAVAILABLE") as error:
            isolation.probe()
        assert error.value.code == "ISOLATION_UNAVAILABLE"
        assert error.value.__cause__ is None
    finally:
        isolation._probe.cache_clear()


@pytest.mark.parametrize(
    "missing", [b"--cap-drop", b"--disable-userns", b"--assert-userns-disabled"]
)
def test_missing_hardening_flag_fails_closed(monkeypatch, missing):
    flags = {b"--cap-drop", b"--disable-userns", b"--assert-userns-disabled"} - {missing}
    monkeypatch.setattr(isolation, "_bwrap", lambda: "/fake/bwrap")
    monkeypatch.setattr(
        isolation.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0, b" ".join(flags)),
    )
    isolation._supported_flags.cache_clear()
    try:
        with pytest.raises(IsolationError, match="ISOLATION_UNAVAILABLE"):
            isolation.sandbox_command([], read_only_files={}, writable_files={})
    finally:
        isolation._supported_flags.cache_clear()


def test_probe_rejects_unisolated_process(monkeypatch):
    isolation._probe.cache_clear()
    monkeypatch.setattr(isolation, "sandbox_command", lambda argv, **kwargs: list(argv))
    try:
        for _ in range(2):  # A failed isolation check must never be cached as success.
            with pytest.raises(IsolationError, match="ISOLATION_UNAVAILABLE"):
                isolation.probe()
        assert isolation._probe.cache_info().currsize == 0
    finally:
        isolation._probe.cache_clear()


def test_runtime_paths_are_narrow():
    paths = isolation.runtime_paths()
    repo = Path(__file__).resolve().parents[1]
    forbidden = {Path("/"), Path("/home"), Path.home(), repo}
    assert all(p != q and p not in q.parents for p in paths for q in forbidden)
    assert not {Path("/run"), Path("/var/run"), Path("/tmp")}.intersection(paths)
    assert all(p.exists() for p in paths)
    assert all(not any(q in p.parents for q in paths) for p in paths)


@pytest.mark.parametrize(
    "missing",
    [
        "iceshelf_capture",
        "pydantic",
        "pydantic_core",
        "typing_extensions",
        "pikepdf",
        "lxml",
        "PIL",
        "pypdfium2",
        "pypdfium2_cfg",
        "pypdfium2_raw",
        "zxingcpp",
    ],
)
def test_missing_worker_module_refuses_installation_before_sandbox(monkeypatch, missing):
    find_spec = importlib.util.find_spec
    monkeypatch.setattr(
        importlib.util, "find_spec", lambda name: None if name == missing else find_spec(name)
    )
    monkeypatch.setattr(isolation, "sandbox_command", lambda *a, **kw: pytest.fail("started"))
    with pytest.raises(IsolationError) as caught:
        isolation.probe()
    report = error_report(caught.value)
    assert (report.code, report.action) == ("ISOLATION_UNAVAILABLE", "operator")
    assert report.context == {"worker": "unsupported_installation"}
    assert "virtual environment" in report.message


def test_bootstrap_requirements_follow_the_installed_releases(monkeypatch):
    dependencies = {"pydantic": ["typing-inspection>=0.4"], "pikepdf": ["Deprecated (>=1.2)"]}
    monkeypatch.setattr(importlib.metadata, "requires", dependencies.get)
    isolation._worker_modules.cache_clear()
    try:
        assert {"typing_inspection", "deprecated", "wrapt"} <= set(isolation._worker_modules())
        dependencies.update(pydantic=[], pikepdf=['Deprecated; extra == "example"'])
        isolation._worker_modules.cache_clear()
        assert not {"typing_inspection", "deprecated", "wrapt"} & set(isolation._worker_modules())
    finally:
        isolation._worker_modules.cache_clear()


def test_probe_refuses_different_package_origin_after_success(strict_host, tmp_path, monkeypatch):
    from iceshelf_capture.limits import DEFAULT_LIMITS
    from iceshelf_capture.worker_protocol import WorkerRequest
    from iceshelf_capture.worker_runner import run_worker

    # Only the caller's lookup is substituted. The fresh interpreter still sees the
    # installed package at its original location. Both files exist and no PDF is needed.
    other = tmp_path / "synthetic-private-installation.py"
    other.touch()
    find_spec = importlib.util.find_spec
    other_spec = importlib.util.spec_from_file_location("pypdfium2", other)
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda name: other_spec if name == "pypdfium2" else find_spec(name),
    )
    request = WorkerRequest(operation="inventory", input_path=str(tmp_path / "unused.pdf"))
    with pytest.raises(IsolationError) as caught:
        run_worker(request, mode="strict", limits=DEFAULT_LIMITS)
    report = error_report(caught.value)
    assert report.code == "ISOLATION_UNAVAILABLE"
    assert report.context == {"worker": "unsupported_installation"}
    assert "virtual environment" in report.message
    assert "synthetic-private-installation" not in report.model_dump_json()
    assert str(tmp_path) not in report.model_dump_json()


def test_installation_lookup_does_not_import_pdf_or_imaging_libraries():
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-c",
            """
import sys
from iceshelf_capture.isolation_linux import _installation_signature
_installation_signature()
assert not {'pikepdf', 'PIL', 'pypdfium2', 'pypdfium2_raw', 'zxingcpp'} & sys.modules.keys()
""",
        ],
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
