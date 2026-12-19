"""Missing host prerequisites must not silently reduce CI coverage."""

import pytest


@pytest.mark.parametrize("ci", [None, "false", "true"])
def test_skip_or_fail_uses_ci_policy(monkeypatch, ci):
    from tests.prerequisite_helpers import skip_or_fail

    monkeypatch.delenv("ICESHELF_CAPTURE_REQUIRE_PREREQUISITES", raising=False)

    if ci is None:
        monkeypatch.delenv("CI", raising=False)
    else:
        monkeypatch.setenv("CI", ci)
    expected = pytest.fail.Exception if ci == "true" else pytest.skip.Exception
    with pytest.raises(expected, match="synthetic prerequisite unavailable"):
        skip_or_fail("synthetic prerequisite unavailable")
