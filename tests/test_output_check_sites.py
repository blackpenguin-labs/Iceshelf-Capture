"""Every OUTPUT_INVALID raise site names one output check from the vocabulary (#207).

The scanner reads the package source, not the running code: it enumerates every
``output_invalid(...)`` call and fails on any other way to produce ``OUTPUT_INVALID``, so a
new raise without an identifier cannot reach a consumer.
"""

import ast
from pathlib import Path
from typing import get_args

import pytest

from iceshelf_capture.errors import OUTPUT_CHECKS, OutputCheck

SOURCE = Path(__file__).resolve().parents[1] / "src" / "iceshelf_capture"
CODE = "OUTPUT_INVALID"
# Where the code literal itself may appear: its definitions and the protocol validator.
DEFINITIONS = {"errors.py", "worker_protocol.py"}
# Functions that build an IsolationError from a code that is not a literal: the helper and the
# runner, which rebuilds a worker failure that the protocol has already validated.
REBUILDS = {("errors.py", "output_invalid"), ("worker_runner.py", "_classify")}


def scan(name: str, text: str) -> tuple[list[tuple[str, int, str]], list[str]]:
    """The (file, line, check) of every named raise site, and every problem found."""
    sites, problems = [], []
    tree = ast.parse(text)
    owner = {}
    for function in ast.walk(tree):
        if isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
            for node in ast.walk(function):
                owner.setdefault(node, function.name)
    for node in ast.walk(tree):
        where = f"{name}:{getattr(node, 'lineno', 0)}"
        if isinstance(node, ast.Constant) and node.value == CODE and name not in DEFINITIONS:
            problems.append(f"{where}: {CODE} without output_invalid()")
        if not isinstance(node, ast.Call):
            continue
        callee = node.func.attr if isinstance(node.func, ast.Attribute) else None
        callee = node.func.id if isinstance(node.func, ast.Name) else callee
        rebuild = (name, owner.get(node)) in REBUILDS
        if callee == "output_invalid" and not rebuild:
            argument = node.args[0] if len(node.args) == 1 and not node.keywords else None
            if not (isinstance(argument, ast.Constant) and argument.value in OUTPUT_CHECKS):
                problems.append(f"{where}: output_invalid() needs one vocabulary literal")
            else:
                sites.append((name, node.lineno, argument.value))
        elif callee == "IsolationError":
            code = next((k.value for k in node.keywords if k.arg == "code"), None)
            code = node.args[0] if node.args else code
            if not isinstance(code, ast.Constant) and not rebuild:
                problems.append(f"{where}: IsolationError code must be a literal")
            elif isinstance(code, ast.Constant) and code.value == CODE and not rebuild:
                problems.append(f"{where}: {CODE} without output_invalid()")
    return sites, problems


def package_sites() -> tuple[list[tuple[str, int, str]], list[str]]:
    sites, problems = [], []
    for path in sorted(SOURCE.rglob("*.py")):
        found, wrong = scan(path.relative_to(SOURCE).as_posix(), path.read_text("utf-8"))
        sites += found
        problems += wrong
    return sites, problems


def test_every_output_invalid_names_exactly_one_check():
    sites, problems = package_sites()
    assert problems == []
    # 69 literal raises in 0.1.0a22 plus the evidence check that took its code as an argument.
    assert len(sites) >= 70


def test_the_vocabulary_is_exactly_the_checks_that_are_raised():
    sites, _ = package_sites()
    assert set(OUTPUT_CHECKS) == set(get_args(OutputCheck))
    assert {check for _, _, check in sites} == set(OUTPUT_CHECKS)


@pytest.mark.parametrize(
    "source",
    [
        'raise IsolationError("OUTPUT_INVALID")',
        'raise IsolationError(code="OUTPUT_INVALID")',
        'raise CaptureError("x", code="OUTPUT_INVALID")',
        'raise IsolationError("OUTPUT_INVALID", "Rendered raster size differs.")',
        "raise IsolationError(code)",
        "raise output_invalid(check)",
        'raise output_invalid("Output check failed on page 3")',
        'raise output_invalid("output_size", "page_links")',
        'raise output_invalid(check="output_size")',
    ],
)
def test_the_guard_rejects_a_raise_without_one_vocabulary_check(source):
    sites, problems = scan("native_example.py", f"def check(code, check):\n    {source}\n")
    assert sites == [] and problems


def test_the_guard_accepts_a_named_raise_and_the_runner_rebuild():
    sites, problems = scan("native_example.py", 'raise output_invalid("page_links")\n')
    assert (sites, problems) == ([("native_example.py", 1, "page_links")], [])
    rebuild = (
        "def _classify(response):\n"
        "    raise output_invalid(response.check)\n"
        "    raise IsolationError(response.code)\n"
    )
    assert scan("worker_runner.py", rebuild) == ([], [])
    assert scan("native_example.py", rebuild)[1]
