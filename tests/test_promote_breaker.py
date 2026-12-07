"""Per-file inspection failures and the session-scoped promotion circuit breaker."""

import json
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from iceshelf_capture import cli_promote, worker_runner
from iceshelf_capture.cli import app
from iceshelf_capture.errors import CaptureError, IsolationError
from iceshelf_capture.models_promote import PromoteReceipt
from iceshelf_capture.promote import Promoter, promote
from iceshelf_capture.promote_move import new_id
from tests.test_promote import roots as promote_roots

roots = promote_roots


def inventory(*args, **kwargs):
    return SimpleNamespace(inventory=SimpleNamespace(source=SimpleNamespace(page_count=1)))


def failure(code):
    def fail(*args, **kwargs):
        raise IsolationError(code)

    return fail


@pytest.mark.parametrize("code", ["WORKER_TIMEOUT", "RESOURCE_LIMIT"])
def test_file_failure_records_code_and_continues(roots, monkeypatch, code):
    staging, spool, state = roots

    def inspect(data, **kwargs):
        if data == b"bad":
            raise IsolationError(code)
        return inventory()

    monkeypatch.setattr(worker_runner, "inventory_snapshot_result", inspect)
    with Promoter(*roots, quiet=0) as promoter:
        (staging / "a.pdf").write_bytes(b"bad")
        (staging / "b.pdf").write_bytes(b"good")
        report = promoter.round()
    (receipt,) = report.quarantined
    assert receipt.reason == "inspect_failed" and receipt.error_code == code
    assert (state / receipt.location).read_bytes() == b"bad"
    persisted = json.loads((state / "receipts" / f"{receipt.id}.quarantined.json").read_bytes())
    assert persisted["error_code"] == code
    assert persisted["schema_version"] == "promote-receipt/2"
    assert report.promoted[0].staging_name == "b.pdf"
    assert len(list(spool.iterdir())) == 1
    # Receipts written before the optional diagnostic field remain readable.
    persisted.pop("error_code")
    persisted["schema_version"] = "promote-receipt/1"
    assert PromoteReceipt.model_validate_json(json.dumps(persisted)).error_code is None


def test_changed_bytes_do_not_keep_inspection_code_or_count(roots, monkeypatch):
    path = roots[0] / "scan.pdf"

    def changed(*args, **kwargs):
        path.write_bytes(b"different bytes")
        raise IsolationError("WORKER_TIMEOUT")

    monkeypatch.setattr(worker_runner, "inventory_snapshot_result", changed)
    with Promoter(*roots, quiet=0, max_consecutive_failures=1) as promoter:
        path.write_bytes(b"original")
        (receipt,) = promoter.round().quarantined
        assert receipt.reason == "unstable"
        assert receipt.error_code is None
        assert promoter.consecutive_failures == 0
        assert (roots[2] / receipt.location).read_bytes() == b"different bytes"


def test_new_terminal_receipt_from_legacy_record_uses_v2(roots):
    (roots[0] / "old.pdf").write_bytes(b"old")
    with Promoter(*roots, quiet=0) as promoter:
        (receipt,) = promoter.round().quarantined
        legacy = receipt.model_copy(update={"schema_version": "promote-receipt/1", "id": new_id()})
        terminal = promoter.handover.receipt(legacy)
        assert terminal.schema_version == "promote-receipt/2"
        path = roots[2] / "receipts" / f"{terminal.id}.quarantined.json"
        assert json.loads(path.read_bytes())["schema_version"] == "promote-receipt/2"


@pytest.mark.parametrize("limit", [None, 1, 2, 4])
def test_breaker_across_rounds_quarantines_before_stop(roots, monkeypatch, limit):
    monkeypatch.setattr(worker_runner, "inventory_snapshot_result", failure("WORKER_TIMEOUT"))
    options = {} if limit is None else {"max_consecutive_failures": limit}
    expected = 3 if limit is None else limit
    with Promoter(*roots, quiet=0, **options) as promoter:
        for index in range(expected):
            (roots[0] / f"{index}.pdf").write_bytes(b"bad")
            if index + 1 == expected:
                with pytest.raises(CaptureError, match=rf"limit {expected}"):
                    promoter.round()
            else:
                assert len(promoter.round().quarantined) == 1
        assert not list(roots[0].iterdir())
        receipts = list((roots[2] / "receipts").glob("*.quarantined.json"))
        assert len(receipts) == expected
        assert all(json.loads(p.read_bytes())["error_code"] == "WORKER_TIMEOUT" for p in receipts)


def test_breaker_trips_within_round_and_leaves_next_file(roots, monkeypatch):
    monkeypatch.setattr(worker_runner, "inventory_snapshot_result", failure("RESOURCE_LIMIT"))
    with Promoter(*roots, quiet=0) as promoter:
        for index in range(4):
            (roots[0] / f"{index}.pdf").write_bytes(b"bad")
        with pytest.raises(CaptureError, match="limit 3"):
            promoter.round()
        assert [p.name for p in roots[0].iterdir()] == ["3.pdf"]
        assert len(list((roots[2] / "receipts").glob("*.quarantined.json"))) == 3


def test_success_resets_but_rejections_and_empty_do_not(roots, monkeypatch):
    with Promoter(*roots, quiet=0, max_consecutive_failures=2) as promoter:
        for index, code in enumerate(
            [
                "WORKER_TIMEOUT",
                "INPUT_REJECTED",
                None,
                "RESOURCE_LIMIT",
                "INPUT_REJECTED",
                "WORKER_TIMEOUT",
            ]
        ):
            monkeypatch.setattr(
                worker_runner,
                "inventory_snapshot_result",
                inventory if code is None else failure(code),
            )
            (roots[0] / f"{index}.pdf").write_bytes(b"data")
            if index == 5:
                with pytest.raises(CaptureError, match="limit 2"):
                    promoter.round()
            else:
                report = promoter.round()
                assert bool(report.promoted) == (code is None)
                if index == 4:
                    (roots[0] / "empty.pdf").write_bytes(b"")
                    assert promoter.round().quarantined[0].reason == "empty"


@pytest.mark.parametrize("code", ["WORKER_CRASH", "OUTPUT_INVALID"])
def test_infrastructure_error_propagates_with_nonzero_counter(roots, monkeypatch, code):
    monkeypatch.setattr(worker_runner, "inventory_snapshot_result", failure("WORKER_TIMEOUT"))
    with Promoter(*roots, quiet=0) as promoter:
        (roots[0] / "timeout.pdf").write_bytes(b"bad")
        assert len(promoter.round().quarantined) == 1
        assert promoter.consecutive_failures == 1
        monkeypatch.setattr(worker_runner, "inventory_snapshot_result", failure(code))
        (roots[0] / "crash.pdf").write_bytes(b"crash")
        with pytest.raises(IsolationError) as caught:
            promoter.round()
        assert caught.value.code == code
        assert promoter.consecutive_failures == 1
        assert (roots[0] / "crash.pdf").read_bytes() == b"crash"
        assert not list(roots[1].iterdir())
        assert len(list((roots[2] / "receipts").iterdir())) == 1


def test_breaker_partial_report_consumes_recovery_and_withdrawn(roots, monkeypatch):
    from iceshelf_capture.promote import PromotionBreakerTripped

    (roots[0] / "startup.pdf").write_bytes(b"old")
    monkeypatch.setattr(worker_runner, "inventory_snapshot_result", failure("WORKER_TIMEOUT"))
    with Promoter(*roots, quiet=0, max_consecutive_failures=1) as promoter:
        (recovered,) = promoter.round().quarantined
        promoter.recovered = [recovered]
        promoter.startup_names.add("already-handled.pdf")
        promoter.completion.withdrawn = 2
        (roots[0] / "new.pdf").write_bytes(b"bad")
        with pytest.raises(PromotionBreakerTripped) as caught:
            promoter.round()
        assert caught.value.report.quarantined[0] == recovered
        assert len(caught.value.report.quarantined) == 2
        assert caught.value.report.withdrawn == 2
        assert promoter.recovered == []
        assert promoter.startup_names == set()
        assert promoter.completion.withdrawn == 0


@pytest.mark.parametrize("limit", [0, -1, True, 1.5])
def test_python_limit_validation(roots, limit):
    with pytest.raises(CaptureError, match="positive integer"):
        promote(*roots, once=True, max_consecutive_failures=limit)


@pytest.mark.parametrize("value", ["0", "-1", "nope"])
def test_cli_rejects_invalid_limit(roots, value):
    result = CliRunner().invoke(
        app,
        [
            "promote",
            str(roots[0]),
            str(roots[1]),
            "--state",
            str(roots[2]),
            "--once",
            "--max-consecutive-failures",
            value,
        ],
    )
    assert result.exit_code == 2
    assert "Invalid value" in result.output


@pytest.mark.parametrize("value", [None, "5"])
def test_cli_passes_limit(roots, monkeypatch, value):
    seen = []
    monkeypatch.setattr(cli_promote, "promote", lambda *args, **kwargs: seen.append(kwargs))
    arguments = ["promote", str(roots[0]), str(roots[1]), "--state", str(roots[2]), "--once"]
    if value is not None:
        arguments += ["--max-consecutive-failures", value]
    result = CliRunner().invoke(app, arguments)
    assert result.exit_code == 0, result.output
    assert seen[0]["max_consecutive_failures"] == (3 if value is None else 5)
