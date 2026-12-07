"""Bounded scanner validation and command lifecycle checks."""

import json
import os
import signal
import subprocess
import sys

import pytest
import test_promote as helpers

from iceshelf_capture import promote as promote_module
from iceshelf_capture.promote import Promoter, promote

roots = helpers.roots
clock = helpers.clock
settle = helpers.settle


@pytest.mark.parametrize(
    "kind,reason",
    [
        ("empty", "empty"),
        ("large", "too_large"),
        ("invalid", "invalid_name"),
        ("reserved", "invalid_name"),
    ],
)
def test_validation_reasons_before_parser(roots, monkeypatch, kind, reason):
    staging, spool, state = roots
    monkeypatch.setattr(promote_module, "MAX_INPUT_BYTES", 10)
    with Promoter(*roots, quiet=0) as promoter:
        name = {"invalid": os.fsdecode(b"bad-\xff.pdf"), "reserved": "intake.json"}.get(
            kind, "scan.pdf"
        )
        data = {"empty": b"", "large": b"x" * 11}.get(kind, b"x")
        (staging / name).write_bytes(data)
        receipt = promoter.round().quarantined[0]
        assert receipt.reason == reason
        assert bytes.fromhex(receipt.staging_name_hex) == os.fsencode(name)
        assert (
            state / "quarantine" / os.fsdecode(os.fsencode(receipt.id + "-" + name))
        ).read_bytes() == data
    assert not list(spool.iterdir())


def test_long_original_name_is_retained_in_receipt(roots):
    name = "a" * 251 + ".pdf"
    (roots[0] / name).write_bytes(b"x")
    with Promoter(*roots) as promoter:
        receipt = promoter.round().quarantined[0]
    assert receipt.staging_name == name
    assert len(next((roots[2] / "quarantine").iterdir()).name.encode()) == 255


@pytest.mark.parametrize(
    "argument,value",
    [("quiet", -1), ("quiet", float("nan")), ("interval", 0), ("interval", float("inf"))],
)
def test_bad_timing_is_rejected(roots, argument, value):
    with pytest.raises(ValueError):
        promote(*roots, once=True, **{argument: value})


def test_attrib_restarts_quiet_period(roots, source, clock):
    path = roots[0] / "scan.pdf"
    with Promoter(*roots, quiet=0.2) as promoter:
        path.write_bytes(source.read_bytes())
        assert promoter.round().waiting
        clock(0.22)
        os.utime(path, None)
        assert promoter.round().waiting
        assert settle(promoter, clock).promoted


def test_modify_after_close_waits_for_next_close(roots, source, clock):
    path = roots[0] / "scan.pdf"
    with Promoter(*roots, quiet=0.2) as promoter:
        path.write_bytes(source.read_bytes())
        promoter.round()
        with path.open("ab") as stream:
            stream.write(b"\n")
            stream.flush()
            promoter.round()
            clock(0.22)
            assert promoter.round().waiting
        assert settle(promoter, clock).promoted


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGINT])
def test_cli_finishes_round_then_stops(roots, number):
    staging, spool, state = roots
    (staging / "old.pdf").write_bytes(b"unobserved")
    process = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "from iceshelf_capture.cli import app; app()",
            "promote",
            str(staging),
            str(spool),
            "--state",
            str(state),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        line = process.stdout.readline()
        if not line:
            stdout, stderr = process.communicate(timeout=15)
            pytest.fail(f"No report from CLI: {stdout!r} {stderr!r}")
        assert json.loads(line)["quarantined"][0]["reason"] == "unobserved_close"
        process.send_signal(number)
        assert process.wait(timeout=15) == 0
    finally:
        if process.poll() is None:
            process.kill()
        process.communicate()
