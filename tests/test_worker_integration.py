"""Orchestration, defaults, and CLI assurances across the worker boundary."""

import json
from dataclasses import replace

import pytest
from typer.testing import CliRunner

from iceshelf_capture import execution, isolation_linux, limits, worker_runner
from iceshelf_capture.cli import app
from iceshelf_capture.core import apply_plan, create_plan, inspect_pdf
from iceshelf_capture.errors import IsolationError


def test_apply_uses_fresh_inventory_transform_and_verifier(source, tmp_path, monkeypatch):
    plan = create_plan(source, ((2, 90),), isolation="limits-only")
    operations = []
    real = worker_runner.run_worker

    def record(request, **kwargs):
        operations.append(request.operation)
        return real(request, **kwargs)

    monkeypatch.setattr(worker_runner, "run_worker", record)
    monkeypatch.setattr(execution, "run_worker", record)
    manifest = apply_plan(plan, source, tmp_path / "out", isolation="limits-only")
    assert operations == ["inventory", "transform", "verify"]
    assert manifest.engine_versions["isolation"] == "limits-only"
    assert manifest.engine_versions["pikepdf"]
    assert manifest.engine_versions["qpdf"]


def test_default_is_read_at_call_time_and_strict_fails_closed(source, monkeypatch):
    calls = []

    def unavailable():
        calls.append("strict")
        raise IsolationError("ISOLATION_UNAVAILABLE")

    monkeypatch.setattr(isolation_linux, "probe", unavailable)
    monkeypatch.setattr(limits, "DEFAULT_MODE", "limits-only")
    assert inspect_pdf(source).source.page_count == 3
    monkeypatch.setattr(limits, "DEFAULT_MODE", "strict")
    with pytest.raises(IsolationError, match="ISOLATION_UNAVAILABLE"):
        inspect_pdf(source)
    assert calls == ["strict"]


def test_overall_apply_deadline_prevents_complete(source, tmp_path, monkeypatch):
    plan = create_plan(source, ((2, 90),), isolation="limits-only")
    original = source.read_bytes()
    real_run = worker_runner.run_worker
    budget = 0.05
    monkeypatch.setattr(
        limits,
        "DEFAULT_LIMITS",
        replace(limits.DEFAULT_LIMITS, wall_seconds_per_apply=budget),
    )

    def inject(request, **kwargs):
        return real_run(
            request.model_copy(update={"test_operation": "sleep"}),
            allow_test_operations=True,
            **kwargs,
        )

    monkeypatch.setattr(worker_runner, "run_worker", inject)
    with pytest.raises(IsolationError, match="WORKER_TIMEOUT"):
        apply_plan(plan, source, tmp_path / "out", isolation="limits-only")
    assert source.read_bytes() == original
    assert not (tmp_path / "out/COMPLETE").exists()


def test_cli_explicit_limits_only_warns(source):
    result = CliRunner().invoke(
        app, ["inspect", str(source), "--json", "--isolation", "limits-only"]
    )
    assert result.exit_code == 0
    assert json.loads(result.stdout)["source"]["page_count"] == 3
    assert result.stderr == "Warning: limits-only isolation is for trusted local input only.\n"


def test_cli_explicit_strict_does_not_downgrade(source, monkeypatch):
    def unavailable():
        raise IsolationError("ISOLATION_UNAVAILABLE")

    monkeypatch.setattr(isolation_linux, "probe", unavailable)
    result = CliRunner().invoke(app, ["inspect", str(source), "--isolation", "strict"])
    assert result.exit_code == 1
    assert result.stdout == ""
    assert result.stderr.startswith("Error: ISOLATION_UNAVAILABLE:")
    assert "Warning:" not in result.stderr
