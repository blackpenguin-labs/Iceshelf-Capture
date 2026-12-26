"""Print or check the lowest admitted version of every direct runtime dependency (#58).

    python scripts/dependency_floors.py            requirements "name==floor", from pyproject.toml
    python scripts/dependency_floors.py --check    fail unless this environment has the floors

The check reads the floors from the metadata of the installed wheel, so it also fails for a
wheel that was not built from this pyproject.toml. Standard library only: it runs in an
environment that holds nothing but the wheel and its dependencies.
"""

import argparse
import re
import sys
import tomllib
from importlib.metadata import requires, version
from pathlib import Path

PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"
PACKAGE = "iceshelf-capture"


def floors(requirements: list[str]) -> dict[str, str]:
    """The ``>=`` bound of each requirement; one without a single such bound is an error."""
    found = {}
    for requirement in requirements:
        name = re.match(r"[A-Za-z0-9._-]+", requirement)
        bounds = re.findall(r">=\s*([0-9][0-9.]*)", requirement)
        if name is None or len(bounds) != 1:
            raise ValueError(f"no single lower bound in {requirement!r}")
        found[name.group().lower()] = bounds[0]
    return found


def declared() -> dict[str, str]:
    return floors(tomllib.loads(PYPROJECT.read_text())["project"]["dependencies"])


def packaged() -> dict[str, str]:
    """Floors in the installed wheel's metadata, without the requirements of its extras."""
    return floors([line for line in requires(PACKAGE) or [] if "extra ==" not in line])


def release(value: str) -> tuple[int, ...]:
    """``10.10`` and ``10.10.0`` name the same release; a pre- or post-release does not."""
    if not re.fullmatch(r"\d+(\.\d+)*", value):
        return (-1,)
    parts = [int(part) for part in value.split(".")]
    while parts and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def differences() -> list[str]:
    expected = declared()
    problems = [] if packaged() == expected else [f"wheel {packaged()}, pyproject {expected}"]
    for name, floor in expected.items():
        installed = version(name)
        if release(installed) != release(floor):
            problems.append(f"{name} {installed} is installed, the floor is {floor}")
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true")
    if not parser.parse_args().check:
        print("\n".join(f"{name}=={floor}" for name, floor in declared().items()))
        return 0
    problems = differences()
    print("\n".join(problems) or f"lowest admitted versions installed: {declared()}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
