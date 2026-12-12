"""The CI shards split the suite into disjoint parts that together hold every test (#30)."""

import os
import subprocess
import sys

import pytest

from tests.ci_workflow_helpers import ROOT
from tests.shard_selection import ENVIRONMENT, parse, shard_of, split

NODEIDS = [f"tests/test_m{m}.py::test_{t}[{p}]" for m in range(7) for t in range(9) for p in "ab"]


@pytest.mark.parametrize("total", [1, 2, 4, 5])
def test_the_shards_are_disjoint_and_complete(total):
    seen: list[str] = []
    for index in range(1, total + 1):
        kept, deselected = split(NODEIDS, index, total)
        assert sorted(kept + deselected) == sorted(NODEIDS)
        seen += kept
    assert sorted(seen) == sorted(NODEIDS)


def test_the_split_is_stable_and_keeps_collection_order():
    """Every xdist worker and every CI job must compute the same shard for a node ID."""
    kept, _ = split(NODEIDS, 2, 4)
    assert kept == [nodeid for nodeid in NODEIDS if shard_of(nodeid, 4) == 2]
    assert shard_of("tests/test_cli.py::test_version", 4) == shard_of(
        "tests/test_cli.py::test_version", 4
    )


def test_four_shards_are_roughly_even():
    counts = [len(split(NODEIDS, index, 4)[0]) for index in range(1, 5)]
    assert min(counts) >= len(NODEIDS) // 4 * 0.6, counts


@pytest.mark.parametrize("value,expected", [("1/1", (1, 1)), ("2/4", (2, 4)), ("4/4", (4, 4))])
def test_a_valid_value_parses(value, expected):
    assert parse(value) == expected


@pytest.mark.parametrize("value", ["", "0/4", "5/4", "1/0", "2", "a/4", "2/b", "-1/4", "1/4/2"])
def test_an_invalid_value_is_rejected(value):
    with pytest.raises(ValueError, match=ENVIRONMENT):
        parse(value)


def collect(value: str | None) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k != ENVIRONMENT}
    if value is not None:
        env[ENVIRONMENT] = value
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--collect-only",
            "-q",
            "-p",
            "no:cacheprovider",
            "tests/test_shard_selection.py",
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_an_invalid_value_stops_pytest_instead_of_running_everything():
    result = collect("5/4")
    assert result.returncode == 4, result.stdout + result.stderr
    assert ENVIRONMENT in result.stderr


def test_the_collected_shards_add_up_to_the_unsharded_collection():
    def ids(result: subprocess.CompletedProcess[str]) -> list[str]:
        assert result.returncode == 0, result.stdout + result.stderr
        return [line for line in result.stdout.splitlines() if "::" in line]

    full = ids(collect(None))
    parts = [ids(collect(f"{index}/3")) for index in range(1, 4)]
    assert sorted(sum(parts, [])) == sorted(full) and all(parts)
