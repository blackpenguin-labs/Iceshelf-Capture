"""core aggregates the strict shards, core-checks and core-floors into one required check (#30).

The strict suite runs in the matrix job core-tests, one shard per VM, and the wheel smokes in
core-checks. core-floors repeats the suite with the lowest admitted dependencies (#58). core runs
no code of its own: it only turns their results into the required check.
"""

import re
import subprocess

import pytest

from tests.ci_workflow_helpers import command, job, steps

SHARDED = pytest.mark.parametrize("name", ["core-tests", "core-floors"])


def matrix_shards(name: str) -> list[int]:
    body = job(name)
    lines = [line.strip() for line in body if line.strip().startswith("shard: [")]
    assert len(lines) == 1, lines
    return [int(value) for value in re.findall(r"\d+", lines[0])]


def shard_total(name: str) -> int:
    lines = [line.strip() for line in job(name) if "ICESHELF_CAPTURE_TEST_SHARD:" in line]
    total = len(matrix_shards(name))
    assert lines == [f"ICESHELF_CAPTURE_TEST_SHARD: ${{{{ matrix.shard }}}}/{total}"]
    return int(lines[0].rsplit("/", 1)[1])


@SHARDED
def test_the_matrix_lists_every_shard_of_the_total_exactly_once(name):
    """A missing index would silently drop that shard's tests from CI."""
    total = shard_total(name)
    assert total >= 2
    assert matrix_shards(name) == list(range(1, total + 1))


@SHARDED
def test_a_red_shard_does_not_cancel_the_others(name):
    assert "      fail-fast: false" in job(name)


@pytest.mark.parametrize(
    "name,runner",
    [("core-tests", "uv run --no-sync pytest"), ("core-floors", '"$env/bin/python" -m pytest')],
)
def test_each_shard_runs_the_whole_selection_through_pytest_xdist(name, runner):
    """No path argument: the shard hook in tests/conftest.py decides, not a hand-kept list."""
    found = steps(name)
    runs = [command(step) or "" for step in found if "pytest" in (command(step) or "")]
    assert len(runs) == 1
    assert runs[0].strip().splitlines()[-1] == f'{runner} -n "$workers"'


def test_core_depends_on_every_part_and_is_never_skipped():
    body = job("core")
    assert "    needs: [scope, core-tests, core-checks, core-floors]" in body
    assert [line.strip() for line in body if line.startswith("    if:")] == ["if: ${{ always() }}"]


def test_core_runs_no_code_of_its_own():
    found = steps("core")
    assert len(found) == 1
    text = "\n".join(found[0])
    assert "uses:" not in text and "uv " not in text and "pytest" not in text


def decide(
    scope: str, code: str, tests: str, checks: str, floors: str, draft: str = "false"
) -> int:
    script = command(steps("core")[0])
    assert script is not None
    env = {"SCOPE": scope, "CODE": code, "TESTS": tests, "CHECKS": checks, "FLOORS": floors}
    env |= {"DRAFT": draft, "PATH": "/usr/bin:/bin"}
    done = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return done.returncode


@pytest.mark.parametrize(
    "scope,code,tests,checks,floors",
    [
        ("success", "true", "success", "success", "success"),
        ("success", "false", "skipped", "skipped", "skipped"),
    ],
)
def test_core_passes_for_green_parts_or_a_documentation_only_change(
    scope, code, tests, checks, floors
):
    assert decide(scope, code, tests, checks, floors) == 0


@pytest.mark.parametrize(
    "scope,code,tests,checks,floors",
    [
        ("success", "true", "failure", "success", "success"),
        ("success", "true", "success", "success", "failure"),
        ("success", "true", "success", "success", "cancelled"),
        ("success", "true", "success", "success", "skipped"),
        ("success", "false", "skipped", "skipped", "failure"),
        ("success", "true", "success", "failure", "success"),
        ("success", "true", "cancelled", "success", "success"),
        ("success", "true", "skipped", "success", "success"),
        ("success", "true", "success", "skipped", "success"),
        ("success", "true", "skipped", "skipped", "skipped"),
        ("success", "false", "failure", "skipped", "skipped"),
        ("success", "false", "skipped", "failure", "skipped"),
        ("failure", "", "success", "success", "success"),
        ("failure", "", "skipped", "skipped", "skipped"),
        ("cancelled", "", "skipped", "skipped", "skipped"),
        ("success", "", "skipped", "skipped", "skipped"),
    ],
)
def test_core_fails_for_any_other_combination(scope, code, tests, checks, floors):
    assert decide(scope, code, tests, checks, floors) != 0


@pytest.mark.parametrize(
    "scope,code,tests,checks,floors",
    [
        ("skipped", "", "skipped", "skipped", "skipped"),
        ("success", "false", "skipped", "skipped", "skipped"),
    ],
)
def test_core_fails_on_a_draft_so_only_the_ready_run_can_satisfy_it(
    scope, code, tests, checks, floors
):
    """#26: a skipped draft run must not leave a green core behind for the ready run's head."""
    assert decide(scope, code, tests, checks, floors, draft="true") != 0
