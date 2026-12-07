"""`iceshelf-capture mail-receive` wiring (#67).

The real process, its options, and the optional extra.
"""

import json
import os
import signal
import smtplib
import ssl
import subprocess
import sys
import threading

import pytest
from typer.testing import CliRunner

import iceshelf_capture
from iceshelf_capture.cli import app
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.mail_receive import load_account, parse_clients, parse_listen
from tests.mail_helpers import LOGIN, PDF, RECIPIENT, SENDER, pdf_message
from tests.thread_signals import STOP_BITS, STOP_SIGNALS, thread_status

CLI = "from iceshelf_capture.cli import app; app()"
# Bound on the stop after a process-directed signal; measured at most 0.12 s (#216).
STOP_BOUND = 10


class StderrReader:
    """Collect stderr on a thread; never block on a sentinel another reader consumed."""

    def __init__(self, process: subprocess.Popen):
        self.lines: list[str] = []
        self.port: int | None = None
        self.ready = threading.Event()
        self.thread = threading.Thread(target=self._pump, args=(process,), daemon=True)
        self.thread.start()

    def _pump(self, process: subprocess.Popen) -> None:
        for line in process.stderr:
            self.lines.append(line)
            if line.startswith("Listening on ") and self.port is None:
                self.port = int(line.rsplit(":", 1)[1])
                self.ready.set()
        self.ready.set()

    def wait_port(self, timeout: float) -> int:
        self.ready.wait(timeout)
        if self.port is None:
            raise AssertionError("receiver did not start: " + "".join(self.lines))
        return self.port

    def text(self) -> str:
        self.thread.join(30)
        return "".join(self.lines)


def start_receiver(tmp_path, tls_material):
    """Start a real `iceshelf-capture mail-receive` on loopback.

    Returns it with its stderr reader and its staging directory.
    """
    staging, state = tmp_path / "staging", tmp_path / "state"
    staging.mkdir()
    state.mkdir()
    account = tmp_path / "account"
    account.write_text(f"{LOGIN[0]}:{LOGIN[1]}\n")
    process = subprocess.Popen(
        [
            sys.executable,
            "-c",
            CLI,
            "mail-receive",
            "--staging",
            str(staging),
            "--state",
            str(state),
            "--listen",
            "127.0.0.1:0",
            "--tls-cert",
            str(tls_material.cert_path),
            "--tls-key",
            str(tls_material.key_path),
            "--allow-client",
            "127.0.0.1",
            "--recipient",
            RECIPIENT,
            "--account-file",
            str(account),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    return process, StderrReader(process), staging


def deliver(port, tls_material):
    """One synthetic scan over STARTTLS and AUTH, as the scanner sends it."""
    context = ssl.create_default_context(cafile=tls_material.cert_path)
    with smtplib.SMTP("127.0.0.1", port, timeout=10) as session:
        session.starttls(context=context)
        session.login(*LOGIN)
        session.sendmail(SENDER, [RECIPIENT], pdf_message())


def assert_one_accepted_receipt(stdout, staging):
    (line,) = stdout.splitlines()
    receipt = json.loads(line)
    assert receipt["schema_version"] == "mail-receipt/1" and receipt["state"] == "accepted"
    assert (staging / receipt["staging_name"]).read_bytes() == PDF


def test_process_receives_mail_and_prints_receipt_lines(tmp_path, tls_material):
    process, reader, staging = start_receiver(tmp_path, tls_material)
    try:
        deliver(reader.wait_port(30), tls_material)
    finally:
        process.send_signal(signal.SIGTERM)
        stdout = process.communicate(timeout=30)[0]
        stderr = reader.text()
    assert process.returncode == 0, stderr
    assert_one_accepted_receipt(stdout, staging)
    # Logs carry reasons, sizes, and hashes only.
    assert SENDER not in stderr and RECIPIENT not in stderr and LOGIN[1] not in stderr
    assert "Epson" not in stderr


@pytest.mark.parametrize("signum", STOP_SIGNALS)
def test_a_stop_signal_sent_to_the_process_stops_it_at_once(tmp_path, tls_material, signum):
    """#216 part B: a process-directed SIGINT or SIGTERM ends the receiver promptly.

    After one delivered message the receiver runs its event-loop thread and an executor
    thread of the message handover; neither blocks the stop signals. The main thread waits
    in ``stop.wait()`` and does not block them either, and a signal sent to the process
    reached it: measured on 2026-12-02, exit code 0 after 0.03 to 0.12 s in 66 of 66 runs,
    also with every CPU busy. A signal sent to one non-main thread (``tgkill``) did not stop
    the receiver within 10 s; production stop signals are sent to the process (``kill``,
    ``systemctl stop``, Ctrl-C to the process group). The test fails when the stop takes
    longer than ``STOP_BOUND`` or the process exits otherwise.
    """
    process, reader, staging = start_receiver(tmp_path, tls_material)
    try:
        deliver(reader.wait_port(30), tls_material)
        pid = process.pid
        status = thread_status(pid)
        assert not int(status[pid]["SigBlk"], 16) & STOP_BITS
        assert len(status) >= 3, status  # main, event loop, and the handover's executor
        os.kill(pid, signum)
        process.wait(timeout=STOP_BOUND)
    finally:
        if process.poll() is None:
            process.kill()
        stdout = process.communicate(timeout=30)[0]
        stderr = reader.text()
    assert process.returncode == 0, stderr
    assert_one_accepted_receipt(stdout, staging)


def test_missing_extra_is_a_clear_error(tmp_path, monkeypatch):
    monkeypatch.delattr(iceshelf_capture, "mail_receive", raising=False)
    monkeypatch.setitem(sys.modules, "iceshelf_capture.mail_receive", None)
    result = CliRunner().invoke(
        app,
        [
            "mail-receive",
            "--staging",
            str(tmp_path),
            "--state",
            str(tmp_path),
            "--listen",
            "127.0.0.1:0",
            "--tls-cert",
            "c",
            "--tls-key",
            "k",
            "--allow-client",
            "127.0.0.1",
            "--recipient",
            RECIPIENT,
            "--account-file",
            "a",
        ],
    )
    assert result.exit_code == 1
    assert "iceshelf-capture[mail]" in result.output


def test_unreadable_configuration_exits_with_error(tmp_path, tls_material):
    result = CliRunner().invoke(
        app,
        [
            "mail-receive",
            "--staging",
            str(tmp_path / "s"),
            "--state",
            str(tmp_path),
            "--listen",
            "127.0.0.1:0",
            "--tls-cert",
            str(tls_material.cert_path),
            "--tls-key",
            str(tls_material.key_path),
            "--allow-client",
            "127.0.0.1",
            "--recipient",
            RECIPIENT,
            "--account-file",
            str(tmp_path / "missing"),
        ],
    )
    assert result.exit_code == 1
    assert "account file" in result.output


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (b"scanner:pa:ss\n", (b"scanner", b"pa:ss")),
        (b"scanner:secret", (b"scanner", b"secret")),
    ],
)
def test_account_file_format(tmp_path, content, expected):
    path = tmp_path / "account"
    path.write_bytes(content)
    account = load_account(path)
    assert (account.login, account.password) == expected
    assert "secret" not in repr(account) and "pa:ss" not in repr(account)


@pytest.mark.parametrize(
    "content", [b"", b"scanner\n", b":secret\n", b"scanner:\n", b"a:b\nc:d\n", b"x" * 5000]
)
def test_account_file_rejects_other_formats(tmp_path, content):
    path = tmp_path / "account"
    path.write_bytes(content)
    with pytest.raises(CaptureError):
        load_account(path)


def test_listen_and_client_parsing():
    assert parse_listen("0.0.0.0:2525") == ("0.0.0.0", 2525)
    assert parse_listen("[::1]:25") == ("::1", 25)
    assert parse_listen("127.0.0.1:0") == ("127.0.0.1", 0)
    for value in ("2525", "host:", "host:x", "host:70000", ":25"):
        with pytest.raises(CaptureError):
            parse_listen(value)
    assert len(parse_clients(["192.0.2.10", "2001:db8::1"])) == 2
    with pytest.raises(CaptureError):
        parse_clients(["scanner.local"])
