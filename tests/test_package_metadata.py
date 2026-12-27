"""The installed distribution declares what the package imports and records (#68, #71)."""

import ast
import re
import sys
from importlib.metadata import packages_distributions, requires, version
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

import iceshelf_capture

PACKAGE = "iceshelf-capture"
SOURCES = Path(iceshelf_capture.__file__).parent


def imported():
    """Top-level modules that any import statement under the package names."""
    names = set()
    for path in SOURCES.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names.update(alias.name.partition(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and not node.level:
                names.add(node.module.partition(".")[0])
    return names - set(sys.stdlib_module_names) - {"iceshelf_capture"}


def test_every_imported_third_party_module_belongs_to_a_declared_dependency():
    declared = {canonicalize_name(Requirement(entry).name) for entry in requires(PACKAGE)}
    providers = packages_distributions()
    undeclared = {
        module
        for module in imported()
        if not declared & {canonicalize_name(name) for name in providers.get(module, ())}
    }
    assert undeclared == set()


def test_the_recorded_version_is_the_version_of_the_installed_distribution():
    assert re.fullmatch(r"\d+\.\d+\.\d+\S*", iceshelf_capture.__version__)
    assert version(PACKAGE) == iceshelf_capture.__version__
