"""core-floors runs the wheel with every direct dependency at its declared floor (#58)."""

import importlib.util
import tomllib

import pytest

from tests.ci_workflow_helpers import ROOT, command, position, steps

SPEC = importlib.util.spec_from_file_location(
    "dependency_floors", ROOT / "scripts" / "dependency_floors.py"
)
floors = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(floors)

DECLARED = {
    "packaging": "24",
    "pikepdf": "10.10",
    "pillow": "13",
    "pydantic": "2.12",
    "pypdfium2": "5.14",
    "typer": "0.19",
    "zxing-cpp": "3.1.1",
}


def named(name: str) -> int:
    return position(steps("core-floors"), lambda step: step[0] == f"      - name: {name}")


INSTALL = "Install the wheel with the lowest admitted direct dependencies"
SMOKE = "Examples and a usage error outside the source tree"
SUITE = "Tests against the installed wheel (strict, parallel, one shard)"


def test_the_leg_builds_installs_checks_and_only_then_runs():
    found = steps("core-floors")
    build = position(found, lambda step: command(step) == "uv build --wheel")
    assert [build + 1, build + 2, build + 3] == [named(INSTALL), named(SMOKE), named(SUITE)]
    install = command(found[named(INSTALL)]).splitlines()
    assert 'uv venv "$env" --python 3.12' in install
    assert install[-1] == '"$env/bin/python" scripts/dependency_floors.py --check'
    assert "dist/*.whl" in install[-3] and '-r "$RUNNER_TEMP/floors.txt"' in install[-2]


def test_the_leg_runs_the_examples_and_expects_exit_2_for_a_usage_error():
    smoke = command(steps("core-floors")[named(SMOKE)])
    for example in ("native_smoke.py", "neutral_consumer.py", "error_report_smoke.py"):
        assert f"examples/{example}" in smoke
    assert smoke.splitlines()[-2:] == [
        '"$env/bin/iceshelf-capture" inspect || status=$?',
        'test "$status" -eq 2',
    ]


def test_the_suite_refuses_the_source_tree():
    assert "c.__file__.startswith(sys.prefix)" in command(steps("core-floors")[named(SUITE)])


def test_every_runtime_dependency_declares_the_documented_floor():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    assert len(project["dependencies"]) == len(DECLARED)
    assert floors.declared() == DECLARED


@pytest.mark.parametrize("requirement", ["pikepdf<11", "pikepdf==10.10", "a>=1,>=2"])
def test_a_requirement_without_a_single_floor_is_an_error(requirement):
    with pytest.raises(ValueError, match="lower bound"):
        floors.floors([requirement])


@pytest.mark.parametrize(
    "installed,problems",
    [
        ({}, 0),
        ({"pikepdf": "10.10.0", "pillow": "13.0.0"}, 0),
        ({"pikepdf": "10.10.1"}, 1),
        ({"pikepdf": "10.10.0.post1"}, 1),
        ({"pikepdf": "9.5.0", "typer": "0.20"}, 2),
    ],
)
def test_the_check_accepts_only_the_floors(monkeypatch, installed, problems):
    monkeypatch.setattr(floors, "packaged", lambda: DECLARED)
    monkeypatch.setattr(floors, "version", lambda name: {**DECLARED, **installed}[name])
    assert len(floors.differences()) == problems


def test_the_check_refuses_a_wheel_with_other_floors(monkeypatch):
    monkeypatch.setattr(floors, "requires", lambda name: ["pikepdf<11,>=9.5"])
    monkeypatch.setattr(floors, "version", lambda name: DECLARED[name])
    assert len(floors.differences()) == 1


def test_the_floors_of_an_extra_are_not_part_of_the_check(monkeypatch):
    lines = ["pikepdf<11,>=10.10", 'aiosmtpd<2,>=1.4.6; extra == "mail"']
    monkeypatch.setattr(floors, "requires", lambda name: lines)
    assert floors.packaged() == {"pikepdf": "10.10"}
