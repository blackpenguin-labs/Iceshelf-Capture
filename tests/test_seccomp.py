"""Install irreversible filters only in disposable real child processes."""

import os
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from iceshelf_capture import isolation_linux, seccomp_linux
from iceshelf_capture.errors import IsolationError

SCRIPT = r"""
import ctypes, errno, io, os, pathlib, socket, subprocess, sys
from iceshelf_capture import seccomp_linux
lib = seccomp_linux._library()
numbers = {}
for name in ('io_uring_setup', 'socket', 'clone3', 'unshare', 'mount_setattr',
             'open_tree', 'pidfd_open'):
    number = lib.seccomp_syscall_resolve_name(name.encode('ascii'))
    assert number != -1, name
    if name == 'clone3' and number < 0:
        continue  # Absent on this architecture, not a callable raw syscall.
    assert number >= 0, (name, number)
    numbers[name] = number
# The installed libseccomp may be older or newer than this syscall; the filter must deny it
# with a library that knows the name and with one that does not.
numbers['open_tree_attr'] = 467
resolve, answer = lib.seccomp_syscall_resolve_name, int(sys.argv[1])
lib.seccomp_syscall_resolve_name = (
    lambda name: answer if name == b'open_tree_attr' else resolve(name)
)
seccomp_linux._library = lambda: lib
libc = ctypes.CDLL(None, use_errno=True)
libc.syscall.restype = ctypes.c_long
seccomp_linux.install_filter()
for name, number in numbers.items():
    ctypes.set_errno(0)
    assert libc.syscall(ctypes.c_long(number), 0, 0, 0, 0, 0, 0) == -1, name
    assert ctypes.get_errno() == errno.EPERM, name

def denied(operation):
    try:
        operation()
    except OSError as error:
        assert error.errno == errno.EPERM, error
    else:
        raise AssertionError('operation allowed')

denied(socket.socket)
denied(os.fork)
denied(lambda: subprocess.run(['/bin/true']))
denied(lambda: os.execv('/bin/true', ['/bin/true']))
# Import native code *after* filtering and exercise a synthetic PDF.
import pikepdf
with pikepdf.Pdf.new() as pdf:
    pdf.add_blank_page()
    data = io.BytesIO()
    pdf.save(data)
with pikepdf.open(io.BytesIO(data.getvalue())) as pdf:
    assert len(pdf.pages) == 1
assert pathlib.Path('/proc/self/status').read_text().split('NoNewPrivs:')[1].split()[0] == '1'
print('ok')
"""


@pytest.mark.parametrize("resolved", [-1, 467])
@pytest.mark.parametrize("sandbox", [False, True])
def test_real_filter(sandbox, resolved):
    try:
        isolation_linux.probe()
    except IsolationError:
        if os.environ.get("CI") == "true":
            pytest.fail("Strict isolation prerequisites unavailable in CI")
        pytest.skip("Strict isolation requires working bubblewrap namespaces and libseccomp")
    command = [sys.executable, "-I", "-B", "-c", SCRIPT, str(resolved)]
    if sandbox:
        command = isolation_linux.sandbox_command(command, read_only_files={}, writable_files={})
    result = subprocess.run(command, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "ok\n"


def test_missing_libseccomp(monkeypatch):
    isolation_linux._probe.cache_clear()
    monkeypatch.setattr(seccomp_linux.ctypes, "CDLL", Mock(side_effect=OSError("missing")))
    try:
        for operation in (isolation_linux.probe, seccomp_linux.install_filter):
            with pytest.raises(IsolationError) as error:
                operation()
            assert error.value.code == "ISOLATION_UNAVAILABLE"
            assert error.value.__cause__ is None
    finally:
        isolation_linux._probe.cache_clear()


@pytest.mark.parametrize("failure", ["init", "resolve", "attr", "rule", "load"])
def test_filter_setup_fails_closed(monkeypatch, failure):
    lib = SimpleNamespace(
        seccomp_init=Mock(return_value=None if failure == "init" else 123),
        seccomp_release=Mock(),
        seccomp_attr_set=Mock(return_value=-1 if failure == "attr" else 0),
        seccomp_syscall_resolve_name=Mock(
            side_effect=lambda name: -1 if failure == "resolve" and name == b"personality" else 41
        ),
        seccomp_rule_add=Mock(return_value=-1 if failure == "rule" else 0),
        seccomp_load=Mock(return_value=-1 if failure == "load" else 0),
    )
    monkeypatch.setattr(seccomp_linux, "_library", lambda: lib)
    monkeypatch.setattr(seccomp_linux.platform, "machine", lambda: "x86_64")
    with pytest.raises(IsolationError) as error:
        seccomp_linux.install_filter()
    assert error.value.code == "ISOLATION_UNAVAILABLE"
    if failure != "init":
        lib.seccomp_release.assert_called_once_with(123)
    else:
        lib.seccomp_release.assert_not_called()
    if failure != "init":
        lib.seccomp_attr_set.assert_called_once_with(123, 2, 0x80000000)
    if failure != "load":
        lib.seccomp_load.assert_not_called()


@pytest.mark.parametrize("rule_result", [0, -1])
def test_pseudo_syscall_is_passed_to_libseccomp(monkeypatch, rule_result):
    lib = SimpleNamespace(
        seccomp_init=Mock(return_value=123),
        seccomp_release=Mock(),
        seccomp_attr_set=Mock(return_value=0),
        seccomp_syscall_resolve_name=Mock(return_value=-10101),
        seccomp_rule_add=Mock(return_value=rule_result),
        seccomp_load=Mock(return_value=0),
    )
    monkeypatch.setattr(seccomp_linux, "_library", lambda: lib)
    monkeypatch.setattr(seccomp_linux.platform, "machine", lambda: "aarch64")
    if rule_result:
        with pytest.raises(IsolationError, match="ISOLATION_UNAVAILABLE"):
            seccomp_linux.install_filter()
        lib.seccomp_load.assert_not_called()
    else:
        seccomp_linux.install_filter()
        assert lib.seccomp_rule_add.call_count == len(seccomp_linux._DENIED)
        lib.seccomp_load.assert_called_once_with(123)
    assert all(call.args[2] == -10101 for call in lib.seccomp_rule_add.call_args_list)
    lib.seccomp_release.assert_called_once_with(123)


def test_unsupported_arch(monkeypatch):
    monkeypatch.setattr(seccomp_linux.platform, "machine", lambda: "unsupported")
    with pytest.raises(IsolationError, match="ISOLATION_UNAVAILABLE"):
        seccomp_linux.install_filter()


@pytest.mark.parametrize("known", [False, True])
def test_a_syscall_newer_than_libseccomp_is_denied_by_number(monkeypatch, known):
    lib = SimpleNamespace(
        seccomp_init=Mock(return_value=123),
        seccomp_release=Mock(),
        seccomp_attr_set=Mock(return_value=0),
        seccomp_syscall_resolve_name=Mock(
            side_effect=lambda name: (467 if known else -1) if name == b"open_tree_attr" else 41
        ),
        seccomp_rule_add=Mock(return_value=0),
        seccomp_load=Mock(return_value=0),
    )
    monkeypatch.setattr(seccomp_linux, "_library", lambda: lib)
    monkeypatch.setattr(seccomp_linux.platform, "machine", lambda: "x86_64")
    seccomp_linux.install_filter()
    numbers = [call.args[2] for call in lib.seccomp_rule_add.call_args_list]
    assert numbers.count(467) == 1 and len(numbers) == len(seccomp_linux._DENIED)
    lib.seccomp_load.assert_called_once_with(123)
