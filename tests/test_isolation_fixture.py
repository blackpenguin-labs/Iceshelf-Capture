"""Regression coverage for isolation defaults before higher-scoped setup."""

import os

import pytest

from iceshelf_capture import limits


@pytest.fixture(scope="module")
def module_isolation_mode():
    return limits.DEFAULT_MODE


def test_module_fixture_uses_selected_isolation(module_isolation_mode):
    assert module_isolation_mode == os.environ.get("ICESHELF_CAPTURE_TEST_ISOLATION", "limits-only")


def test_function_can_override_isolation(monkeypatch):
    selected = os.environ.get("ICESHELF_CAPTURE_TEST_ISOLATION", "limits-only")
    assert limits.DEFAULT_MODE == selected
    override = "strict" if selected == "limits-only" else "limits-only"
    with monkeypatch.context() as patch:
        patch.setattr(limits, "DEFAULT_MODE", override)
        assert limits.DEFAULT_MODE == override
    assert limits.DEFAULT_MODE == selected
