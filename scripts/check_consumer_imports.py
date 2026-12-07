"""Check a host's static Capture imports against the contract and the installed package."""

import argparse
import ast
import importlib
import re
from importlib.metadata import version
from pathlib import Path

CONTRACT = Path(__file__).resolve().parents[1] / "docs" / "consumer-contract.md"
PACKAGE = "iceshelf_capture"


def parse_surface(text: str) -> dict[str, set[str]]:
    """Read every import-table row. Malformed or repeated entries invalidate the contract."""
    surface: dict[str, set[str]] = {}
    for line in text.splitlines():
        cells = [cell.strip() for cell in line.split("|")]
        if len(cells) < 4 or PACKAGE not in cells[1]:
            continue
        module = cells[1].strip("`")
        names = re.findall(r"`(\w+)`", cells[2])
        if (
            not re.fullmatch(r"`iceshelf_capture(\.\w+)*`", cells[1])
            or module in surface
            or not names
            or cells[2] != ", ".join(f"`{name}`" for name in names)
            or len(set(names)) != len(names)
        ):
            raise ValueError(f"malformed import table row for {module}")
        surface[module] = set(names)
    if not surface:
        raise ValueError("the contract contains no import table")
    return surface


def imported(path: Path) -> set[tuple[str, str]]:
    """A (module, name) pair per static import. An empty name denotes the module itself."""
    used = set()
    for node in ast.walk(ast.parse(path.read_bytes(), filename=str(path))):
        if isinstance(node, ast.Import):
            used.update(
                (alias.name, "") for alias in node.names if alias.name.split(".")[0] == PACKAGE
            )
        elif isinstance(node, ast.ImportFrom) and not node.level:
            module = node.module or ""
            if module.split(".")[0] == PACKAGE:
                used.update((module, alias.name) for alias in node.names)
    return used


def import_problems(used: set[tuple[str, str]], surface: dict[str, set[str]]) -> dict[str, str]:
    """Check the documented names against the installed wheel. The host stays unloaded."""
    problems = {}
    for module, name in sorted(used):
        qualified = f"{module}.{name}" if name else module
        try:
            if qualified in surface:  # import package.module, or from package import module
                importlib.import_module(qualified)
            elif name and name in surface.get(module, set()):
                getattr(importlib.import_module(module), name)
            else:
                problems[qualified] = "outside the supported surface"
        except (ImportError, AttributeError):
            problems[qualified] = "unavailable in the installed package"
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="+", type=Path, help="Python source files or directories")
    args = parser.parse_args(argv)
    used = set()
    try:
        for path in args.paths:
            if path.is_dir():
                files = sorted(path.rglob("*.py"))
            elif path.is_file() and path.suffix == ".py":
                files = [path]
            else:
                parser.error(f"expected a Python source file or directory at {path}")
            if not files:
                parser.error(f"no Python source files under {path}")
            for file in files:
                used.update(imported(file))
        if not used:
            parser.error("no static Capture imports in the supplied sources")
        problems = import_problems(used, parse_surface(CONTRACT.read_text()))
        installed = version("iceshelf-capture")
    except (OSError, SyntaxError, ValueError, ImportError) as error:
        parser.exit(1, f"Import check failed: {error}\n")
    print(f"Checked {len(used)} distinct imports against iceshelf-capture {installed}.")
    for qualified, reason in sorted(problems.items()):
        print(f"{qualified}: {reason}")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
