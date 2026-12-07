"""Operator-supplied control files must be regular files (#179).

Every CLI case runs in a subprocess with a timeout, like the #165 PDF-input tests: a
regression reports a timeout error instead of blocking the suite. No process ever opens a
FIFO for writing.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from iceshelf_capture.control_files import read_control_file
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.mail_receive import MAX_ACCOUNT_FILE_BYTES, load_account

CLI = "from iceshelf_capture.cli import app; app()"

# Generous for a rejected run; a blocked FIFO open would exceed it by far.
TIMEOUT_SECONDS = 60

FIXED = "Control file must be a regular file, not a FIFO, device, or directory."
PROFILE = (
    '{"schema_version":"recognition-profile/1","name":"synthetic","revision":1,'
    '"codes":{"symbologies":["QRCode"]}}'
)
OBSERVATIONS = '{"operation":"recognize","source_sha256":"' + "0" * 64 + '","observations":[]}'


def _cli(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", CLI, *arguments, "--isolation", "limits-only"],
        capture_output=True,
        text=True,
        timeout=TIMEOUT_SECONDS,
    )


def _mail_cli(*arguments: str) -> subprocess.CompletedProcess[str]:
    """`mail-receive` has no isolation option; the same subprocess timeout still applies."""
    return subprocess.run(
        [sys.executable, "-c", CLI, "mail-receive", *arguments],
        capture_output=True,
        text=True,
        timeout=TIMEOUT_SECONDS,
    )


def _fifo(path: Path) -> Path:
    os.mkfifo(path, mode=0o600)
    return path


def _text(path: Path, content: str) -> Path:
    path.write_text(content)
    return path


def _rejected(result: subprocess.CompletedProcess[str], control: Path) -> None:
    assert result.returncode == 1, (result.stdout, result.stderr)
    assert FIXED in result.stderr, result.stderr
    assert str(control) not in result.stdout + result.stderr


def test_fifo_plan_rejected_promptly(tmp_path):
    plan = _fifo(tmp_path / "plan.json")
    result = _cli(
        "apply",
        str(plan),
        "--input",
        str(tmp_path / "source.pdf"),
        "--output-dir",
        str(tmp_path / "out"),
    )
    _rejected(result, plan)


def test_fifo_layout_rejected_promptly(tmp_path):
    layout = _fifo(tmp_path / "layout.json")
    result = _cli(
        "plan",
        "compose",
        "--input",
        str(tmp_path / "source.pdf"),
        "--layout",
        str(layout),
        "--output",
        str(tmp_path / "plan.json"),
    )
    _rejected(result, layout)


def test_fifo_profile_rejected_promptly(tmp_path):
    profile = _fifo(tmp_path / "profile.json")
    result = _cli(
        "recognize",
        str(tmp_path / "source.pdf"),
        "--profile",
        str(profile),
        "--output",
        str(tmp_path / "observations.json"),
    )
    _rejected(result, profile)


def test_fifo_boundary_evidence_rejected_promptly(tmp_path):
    observations = _text(tmp_path / "observations.json", OBSERVATIONS)
    profile = _text(tmp_path / "profile.json", PROFILE)
    policy = _fifo(tmp_path / "policy.json")
    result = _cli(
        "propose",
        str(tmp_path / "source.pdf"),
        "--observations",
        str(observations),
        "--profile",
        str(profile),
        "--boundary-policy",
        str(policy),
        "--output",
        str(tmp_path / "proposal.json"),
    )
    _rejected(result, policy)


def test_fifo_observation_set_rejected_promptly(tmp_path):
    profile = _text(tmp_path / "profile.json", PROFILE)
    observations = _fifo(tmp_path / "observations.json")
    result = _cli(
        "propose",
        str(tmp_path / "source.pdf"),
        "--observations",
        str(observations),
        "--profile",
        str(profile),
        "--output",
        str(tmp_path / "proposal.json"),
    )
    _rejected(result, observations)


def test_fifo_account_file_rejected_promptly(tmp_path):
    account = _fifo(tmp_path / "account")
    result = _mail_cli(
        "--staging",
        str(tmp_path / "staging"),
        "--state",
        str(tmp_path / "state"),
        "--listen",
        "127.0.0.1:0",
        "--tls-cert",
        str(tmp_path / "cert.pem"),
        "--tls-key",
        str(tmp_path / "key.pem"),
        "--allow-client",
        "127.0.0.1",
        "--recipient",
        "scan@example.test",
        "--account-file",
        str(account),
    )
    _rejected(result, account)


def test_regular_account_file_still_loads(tmp_path):
    path = _text(tmp_path / "account", "scanner:secret\n")
    account = load_account(path)
    assert (account.login, account.password) == (b"scanner", b"secret")
    assert "secret" not in repr(account)


def test_account_file_over_limit_is_too_large(tmp_path):
    path = tmp_path / "account"
    path.write_bytes(b"scanner:" + b"x" * MAX_ACCOUNT_FILE_BYTES)
    with pytest.raises(CaptureError) as rejected:
        load_account(path)
    assert str(rejected.value) == "The mail account file is too large."


def test_missing_account_file_is_unreadable(tmp_path):
    with pytest.raises(CaptureError) as rejected:
        load_account(tmp_path / "absent")
    assert str(rejected.value) == "Cannot read the mail account file."


def test_regular_file_returned_whole(tmp_path):
    path = _text(tmp_path / "control.json", '{"synthetic":true}')
    assert read_control_file(path, 1024) == b'{"synthetic":true}'


def test_file_of_exactly_limit_bytes(tmp_path):
    path = tmp_path / "control.json"
    path.write_bytes(b"abcd")
    assert read_control_file(path, 4) == b"abcd"


def test_limit_plus_one_byte_is_returned_for_the_caller(tmp_path):
    path = tmp_path / "control.json"
    path.write_bytes(b"abcde")
    assert len(read_control_file(path, 4)) == 5


def test_a_much_larger_file_is_read_only_to_the_bound(tmp_path):
    path = tmp_path / "control.json"
    path.write_bytes(b"x" * 4096)
    assert len(read_control_file(path, 4)) == 5


def test_symlink_to_regular_file_works(tmp_path):
    target = _text(tmp_path / "control.json", "payload")
    link = tmp_path / "link.json"
    link.symlink_to(target)
    assert read_control_file(link, 1024) == b"payload"


def test_symlink_to_fifo_rejected(tmp_path):
    fifo = _fifo(tmp_path / "control.fifo")
    link = tmp_path / "link.json"
    link.symlink_to(fifo)
    with pytest.raises(CaptureError) as rejected:
        read_control_file(link, 1024)
    assert str(rejected.value) == FIXED


def test_directory_rejected(tmp_path):
    directory = tmp_path / "control"
    directory.mkdir()
    with pytest.raises(CaptureError) as rejected:
        read_control_file(directory, 1024)
    assert str(rejected.value) == FIXED


def test_missing_file_raises_oserror(tmp_path):
    with pytest.raises(OSError) as missing:
        read_control_file(tmp_path / "absent.json", 1024)
    assert not isinstance(missing.value, CaptureError)


def test_short_reads_are_accumulated(tmp_path, monkeypatch):
    payload = b"0123456789abcdef" * 4
    path = tmp_path / "control.json"
    path.write_bytes(payload)
    real_read = os.read
    calls: list[int] = []

    def short_read(descriptor: int, size: int) -> bytes:
        calls.append(size)
        return real_read(descriptor, min(size, 3))

    monkeypatch.setattr(os, "read", short_read)

    assert read_control_file(path, 1024) == payload
    assert len(calls) >= 2


def test_oversized_content_with_short_first_read(tmp_path, monkeypatch):
    path = tmp_path / "control.json"
    path.write_bytes(b"x" * 17)
    real_read = os.read

    def short_read(descriptor: int, size: int) -> bytes:
        return real_read(descriptor, min(size, 4))

    monkeypatch.setattr(os, "read", short_read)

    assert len(read_control_file(path, 16)) == 17
