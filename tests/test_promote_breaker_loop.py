"""Exercise the breaker through the public daemon API and CLI error renderer."""

import json

import pytest
from typer.testing import CliRunner

from iceshelf_capture import worker_runner
from iceshelf_capture.cli import app
from iceshelf_capture.errors import CaptureError, IsolationError
from iceshelf_capture.promote import promote
from tests.test_promote import roots as promote_roots
from tests.test_promote_breaker import inventory

roots = promote_roots


@pytest.mark.parametrize("limit", [None, 2])
def test_daemon_exits_after_quarantine(roots, monkeypatch, limit):
    reports = []

    def fail(*args, **kwargs):
        raise IsolationError("RESOURCE_LIMIT", "sensitive test detail")

    def report(value):
        reports.append(value)
        if len(reports) <= expected:
            (roots[0] / f"{len(reports)}.pdf").write_bytes(b"data")

    monkeypatch.setattr(worker_runner, "inventory_snapshot_result", fail)
    options = {} if limit is None else {"max_consecutive_failures": limit}
    expected = 3 if limit is None else limit
    with pytest.raises(CaptureError) as caught:
        promote(*roots, quiet=0, interval=1, on_report=report, **options)
    assert str(caught.value) == (
        f"Promotion stopped: consecutive inspection failure limit {expected} reached."
    )
    assert len(reports) == expected + 1  # initial idle report plus every failure round
    assert len(reports[-1].quarantined) == 1
    assert not list(roots[0].iterdir())
    receipts = list((roots[2] / "receipts").glob("*.quarantined.json"))
    assert len(receipts) == expected
    assert all(json.loads(path.read_bytes())["error_code"] == "RESOURCE_LIMIT" for path in receipts)


def test_cli_breaker_error_is_nonzero_and_fixed(roots, monkeypatch):
    def fail(*args, **kwargs):
        raise IsolationError("WORKER_TIMEOUT", "sensitive test detail")

    # Publish after the real promoter has installed its inotify watch.
    from iceshelf_capture.promote import Promoter

    original = Promoter.__enter__

    def enter(self):
        original(self)
        (roots[0] / "scan.pdf").write_bytes(b"bad")
        return self

    monkeypatch.setattr(Promoter, "__enter__", enter)
    monkeypatch.setattr(worker_runner, "inventory_snapshot_result", fail)
    result = CliRunner().invoke(
        app,
        [
            "promote",
            str(roots[0]),
            str(roots[1]),
            "--state",
            str(roots[2]),
            "--quiet",
            "0",
            "--max-consecutive-failures",
            "1",
        ],
    )
    assert result.exit_code == 1
    report = json.loads(result.stdout)
    assert report["quarantined"][0]["error_code"] == "WORKER_TIMEOUT"
    assert "consecutive inspection failure limit 1 reached" in result.stderr
    assert "sensitive test detail" not in result.output


def test_tripping_round_reports_prior_promotion(roots, monkeypatch):
    reports = []

    def inspect(data, **kwargs):
        if data == b"bad":
            raise IsolationError("RESOURCE_LIMIT")
        return inventory()

    def report(value):
        reports.append(value)
        if len(reports) == 1:
            (roots[0] / "a.pdf").write_bytes(b"good")
            (roots[0] / "b.pdf").write_bytes(b"bad")

    monkeypatch.setattr(worker_runner, "inventory_snapshot_result", inspect)
    with pytest.raises(CaptureError, match="limit 1"):
        promote(*roots, quiet=0, on_report=report, max_consecutive_failures=1)
    assert len(reports) == 2
    assert [r.staging_name for r in reports[-1].promoted] == ["a.pdf"]
    assert [r.staging_name for r in reports[-1].quarantined] == ["b.pdf"]
