"""core aggregates the strict shards and core-checks into one required check (#30).

The strict suite runs in the matrix job core-tests, one shard per VM, and the wheel smokes in
core-checks. core runs no code of its own: it only turns their results into the required check.
"""

import re
import subprocess

import pytest

from tests.ci_workflow_helpers import command, job, steps


def matrix_shards() -> list[int]:
    body = job("core-tests")
    lines = [line.strip() for line in body if line.strip().startswith("shard: [")]
    assert len(lines) == 1, lines
    return [int(value) for value in re.findall(r"\d+", lines[0])]


def shard_total() -> int:
    lines = [line.strip() for line in job("core-tests") if "ICESHELF_CAPTURE_TEST_SHARD:" in line]
    assert lines == [f"ICESHELF_CAPTURE_TEST_SHARD: ${{{{ matrix.shard }}}}/{len(matrix_shards())}"]
    return int(lines[0].rsplit("/", 1)[1])


def test_the_matrix_lists_every_shard_of_the_total_exactly_once():
    """A missing index would silently drop that shard's tests from CI."""
    total = shard_total()
    assert total >= 2
    assert matrix_shards() == list(range(1, total + 1))


def test_a_red_shard_does_not_cancel_the_others():
    assert "      fail-fast: false" in job("core-tests")


def test_each_shard_runs_the_whole_selection_through_pytest_xdist():
    """No path argument: the shard hook in tests/conftest.py decides, not a hand-kept list."""
    found = steps("core-tests")
    runs = [command(step) or "" for step in found if "pytest" in (command(step) or "")]
    assert len(runs) == 1
    assert runs[0].strip().splitlines()[-1] == 'uv run --no-sync pytest -n "$workers"'


def test_core_depends_on_every_part_and_is_never_skipped():
    body = job("core")
    assert "    needs: [scope, core-tests, core-checks]" in body
    assert [line.strip() for line in body if line.startswith("    if:")] == ["if: ${{ always() }}"]


def test_core_runs_no_code_of_its_own():
    found = steps("core")
    assert len(found) == 1
    text = "\n".join(found[0])
    assert "uses:" not in text and "uv " not in text and "pytest" not in text


def decide(scope: str, code: str, tests: str, checks: str, draft: str = "false") -> int:
    script = command(steps("core")[0])
    assert script is not None
    env = {"SCOPE": scope, "CODE": code, "TESTS": tests, "CHECKS": checks, "DRAFT": draft}
    env["PATH"] = "/usr/bin:/bin"
    done = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return done.returncode


@pytest.mark.parametrize(
    "scope,code,tests,checks",
    [
        ("success", "true", "success", "success"),
        ("success", "false", "skipped", "skipped"),
    ],
)
def test_core_passes_for_green_parts_or_a_documentation_only_change(scope, code, tests, checks):
    assert decide(scope, code, tests, checks) == 0


@pytest.mark.parametrize(
    "scope,code,tests,checks",
    [
        ("success", "true", "failure", "success"),
        ("success", "true", "success", "failure"),
        ("success", "true", "cancelled", "success"),
        ("success", "true", "skipped", "success"),
        ("success", "true", "success", "skipped"),
        ("success", "true", "skipped", "skipped"),
        ("success", "false", "failure", "skipped"),
        ("success", "false", "skipped", "failure"),
        ("failure", "", "success", "success"),
        ("failure", "", "skipped", "skipped"),
        ("cancelled", "", "skipped", "skipped"),
        ("success", "", "skipped", "skipped"),
    ],
)
def test_core_fails_for_any_other_combination(scope, code, tests, checks):
    assert decide(scope, code, tests, checks) != 0


@pytest.mark.parametrize(
    "scope,code,tests,checks",
    [("skipped", "", "skipped", "skipped"), ("success", "false", "skipped", "skipped")],
)
def test_core_fails_on_a_draft_so_only_the_ready_run_can_satisfy_it(scope, code, tests, checks):
    """#26: a skipped draft run must not leave a green core behind for the ready run's head."""
    assert decide(scope, code, tests, checks, draft="true") != 0
