"""Offline drift guard between uv.lock and docs/native-licenses.md (#25).

The guard reads only ``uv.lock`` (via stdlib ``tomllib``) and ``docs/native-licenses.md``.
It needs no network access and does not inspect the installed virtual environment.

Closure and version rules:
- Starts from ``iceshelf-capture``'s runtime ``dependencies`` in ``uv.lock``; the
  ``dev`` dependency group is excluded.
- Includes marker-limited dependencies (such as ``colorama`` under
  ``sys_platform == 'win32'``) conservatively so every platform-reachable runtime package
  has an inventory entry.
- Optional extras declared under ``optional-dependencies`` (such as ``mail``) are excluded
  from the default runtime closure and guarded separately against their own section.
- Compares the ``Locked version`` column of both tables against every matching
  ``[[package]]`` entry in ``uv.lock`` (including multi-version marker forks) so a lock
  bump forces re-checking the new distribution's license metadata.
"""

from __future__ import annotations

import copy
import re
import tomllib
from collections import deque
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
LOCK_FILE = REPO_ROOT / "uv.lock"
INVENTORY_FILE = REPO_ROOT / "docs" / "native-licenses.md"
PROJECT_NAME = "iceshelf-capture"

RUNTIME_HEADING = "## Locked runtime Python dependencies"
MAIL_EXTRA_HEADING = "### Optional extra `mail`"

_RECHECK_GUIDANCE = (
    "Re-check each changed package's license, classifiers, license files, and bundled "
    "notices against the new distribution's .dist-info metadata after `uv sync --locked`; "
    "do not edit only the version number."
)


def normalize_name(name: str) -> str:
    """PEP 503 package name normalization."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _index_packages(lock: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    by_name: dict[str, list[dict[str, Any]]] = {}
    for entry in lock.get("package", []):
        by_name.setdefault(normalize_name(entry["name"]), []).append(entry)
    return by_name


def runtime_closure_from_lock(
    lock: dict[str, Any],
    *,
    project_name: str = PROJECT_NAME,
    include_extras: tuple[str, ...] = (),
) -> set[str]:
    """Compute the transitive runtime package closure from a parsed uv.lock dict.

    Follows ``dependencies`` conservatively across all environment markers (never
    ``dev-dependencies``). Optional extras are included only when explicitly named in
    ``include_extras``.
    """
    by_name = _index_packages(lock)
    root_name = normalize_name(project_name)
    roots = by_name.get(root_name)
    if not roots:
        raise ValueError(f"Root package {project_name!r} not found in lock data.")

    # Queue items are (normalized_package_name, optional_extra_name_or_None).
    queue: deque[tuple[str, str | None]] = deque([(root_name, None)])
    for extra in include_extras:
        queue.append((root_name, normalize_name(extra)))

    visited: set[tuple[str, str | None]] = set()
    closure: set[str] = set()

    while queue:
        pkg_name, extra_name = queue.popleft()
        if (pkg_name, extra_name) in visited:
            continue
        visited.add((pkg_name, extra_name))

        entries = by_name.get(pkg_name)
        if not entries:
            raise ValueError(f"Referenced package {pkg_name!r} has no [[package]] entry in lock.")

        if pkg_name != root_name:
            closure.add(pkg_name)

        for entry in entries:
            if extra_name is None:
                edges = entry.get("dependencies", [])
            else:
                opt_map = {
                    normalize_name(k): v for k, v in entry.get("optional-dependencies", {}).items()
                }
                edges = opt_map.get(extra_name, [])

            for dep in edges:
                dep_name = normalize_name(dep["name"])
                queue.append((dep_name, None))
                for dep_extra in dep.get("extra", []):
                    queue.append((dep_name, normalize_name(dep_extra)))

    return closure


def locked_versions_by_package(
    lock: dict[str, Any],
    packages: set[str],
) -> dict[str, tuple[str, ...]]:
    """Return sorted unique locked versions for every package in ``packages``.

    ``uv.lock`` can contain more than one ``[[package]]`` entry for one name when
    resolution forks by marker; every version is collected rather than picking one.
    """
    by_name = _index_packages(lock)
    versions: dict[str, tuple[str, ...]] = {}
    for pkg in sorted(packages):
        entries = by_name.get(pkg)
        if not entries:
            raise ValueError(f"Referenced package {pkg!r} has no [[package]] entry in lock.")
        found: set[str] = set()
        for entry in entries:
            ver = entry.get("version")
            if not isinstance(ver, str) or not ver.strip():
                raise ValueError(f"Package {pkg!r} has a [[package]] entry without a version.")
            found.add(ver.strip())
        versions[pkg] = tuple(sorted(found))
    return versions


def _parse_version_cell(pkg_name: str, cell: str, heading: str) -> tuple[str, ...]:
    tokens = re.findall(r"`([^`]+)`", cell)
    remainder = re.sub(r"`[^`]+`", "", cell)
    if not tokens or re.search(r"[^\s,]", remainder):
        raise AssertionError(
            f"Invalid Locked version cell for {pkg_name!r} under {heading!r}: {cell.strip()!r}. "
            "Expected backtick-quoted version(s) separated by commas."
        )
    cleaned = [tok.strip() for tok in tokens]
    if any(not tok for tok in cleaned) or len(cleaned) != len(set(cleaned)):
        raise AssertionError(
            f"Duplicate or empty version in cell for {pkg_name!r} under {heading!r}: "
            f"{cell.strip()!r}"
        )
    return tuple(sorted(cleaned))


def documented_versions_in_section(markdown: str, heading: str) -> dict[str, tuple[str, ...]]:
    """Return normalized package -> sorted documented versions for a Markdown table section."""
    if heading not in markdown:
        raise AssertionError(f"Heading {heading!r} not found in inventory markdown.")
    level = len(heading) - len(heading.lstrip("#"))
    after = markdown.split(heading, 1)[1]
    stop = re.search(rf"^#{{1,{level}}}\s+", after, flags=re.MULTILINE)
    section = after[: stop.start()] if stop else after

    if not re.search(r"^\| Package \| Locked version \|", section, flags=re.MULTILINE):
        raise AssertionError(f"Expected '| Package | Locked version |' header under {heading!r}.")

    rows = re.findall(
        r"^\| `([A-Za-z0-9][A-Za-z0-9._-]*)` \|([^|]+)\|",
        section,
        flags=re.MULTILINE,
    )
    documented: dict[str, tuple[str, ...]] = {}
    duplicates: set[str] = set()
    for raw_name, version_cell in rows:
        name = normalize_name(raw_name)
        if name in documented:
            duplicates.add(name)
        else:
            documented[name] = _parse_version_cell(name, version_cell, heading)

    if duplicates:
        raise AssertionError(
            f"Duplicate package entries under {heading!r}: {', '.join(sorted(duplicates))}"
        )
    return documented


def documented_packages_in_section(markdown: str, heading: str) -> set[str]:
    """Return normalized package names from the first-column backtick cells of a section."""
    return set(documented_versions_in_section(markdown, heading))


def assert_section_matches_lock(
    lock: dict[str, Any],
    inventory_markdown: str,
    heading: str,
    packages: set[str],
) -> None:
    """Verify package membership and locked versions for one inventory table."""
    documented = documented_versions_in_section(inventory_markdown, heading)
    missing = sorted(packages - set(documented))
    assert not missing, (
        f"Locked packages missing under {heading!r} in docs/native-licenses.md: "
        + ", ".join(missing)
    )
    extra_rows = sorted(set(documented) - packages)
    assert not extra_rows, (
        f"Unexpected packages listed under {heading!r} in docs/native-licenses.md: "
        + ", ".join(extra_rows)
    )

    locked = locked_versions_by_package(lock, packages)
    mismatches = [
        f"  {pkg}: documented={', '.join(documented[pkg])}, locked={', '.join(locked[pkg])}"
        for pkg in sorted(packages)
        if documented[pkg] != locked[pkg]
    ]
    assert not mismatches, (
        f"Locked version drift under {heading!r} in docs/native-licenses.md:\n"
        + "\n".join(mismatches)
        + "\n"
        + _RECHECK_GUIDANCE
    )


def assert_runtime_inventory_covers_lock(lock: dict[str, Any], inventory_markdown: str) -> None:
    """Verify the runtime table covers every locked runtime package at its exact locked version."""
    closure = runtime_closure_from_lock(lock)
    assert_section_matches_lock(lock, inventory_markdown, RUNTIME_HEADING, closure)


def assert_mail_extra_inventory_matches_lock(lock: dict[str, Any], inventory_markdown: str) -> None:
    """Verify the optional mail-extra table matches every mail-only package and locked version."""
    base = runtime_closure_from_lock(lock)
    mail_only = runtime_closure_from_lock(lock, include_extras=("mail",)) - base
    assert_section_matches_lock(lock, inventory_markdown, MAIL_EXTRA_HEADING, mail_only)


def _load_lock() -> dict[str, Any]:
    return tomllib.loads(LOCK_FILE.read_text(encoding="utf-8"))


def test_locked_runtime_closure_matches_inventory_exactly():
    lock = _load_lock()
    inventory = INVENTORY_FILE.read_text(encoding="utf-8")

    closure = runtime_closure_from_lock(lock)
    assert_runtime_inventory_covers_lock(lock, inventory)
    # Marker-limited runtime dependencies are retained conservatively even on Linux.
    assert "colorama" in closure
    # Dev, evaluation, and optional-extra packages stay outside the default runtime closure.
    for excluded in ("pytest", "ruff", "reportlab", "pyarrow", "numpy", "onnxruntime", "aiosmtpd"):
        assert excluded not in closure


@pytest.mark.parametrize("replacement", ["", "| `pikepdf` | `0.0.0` | synthetic drift |"])
def test_edited_runtime_inventory_fails_the_fast_contract(replacement):
    """A docs-only edit that drops a package or changes its version must fail fast."""
    inventory = INVENTORY_FILE.read_text(encoding="utf-8")
    changed, count = re.subn(
        r"^\| `pikepdf` \|.*$", replacement, inventory, count=1, flags=re.MULTILINE
    )
    assert count == 1
    with pytest.raises(AssertionError, match="pikepdf"):
        assert_runtime_inventory_covers_lock(_load_lock(), changed)


def test_optional_mail_extra_closure_matches_inventory():
    lock = _load_lock()
    inventory = INVENTORY_FILE.read_text(encoding="utf-8")

    base = runtime_closure_from_lock(lock)
    mail_only = runtime_closure_from_lock(lock, include_extras=("mail",)) - base
    assert mail_only == {"aiosmtpd", "atpublic", "attrs"}
    assert_mail_extra_inventory_matches_lock(lock, inventory)


@pytest.mark.parametrize(
    "attachment",
    ["direct", "transitive", "marker_limited"],
)
def test_synthetic_lock_with_extra_runtime_package_fails_naming_it(attachment: str):
    """Negative case: adding one undocumented package to a synthetic lock must fail naming it."""
    lock = copy.deepcopy(_load_lock())
    inventory = INVENTORY_FILE.read_text(encoding="utf-8")

    extra_pkg = "synthetic-unlisted-runtime-dep"
    lock["package"].append({"name": extra_pkg, "version": "1.0.0"})

    if attachment == "direct":
        target = next(p for p in lock["package"] if normalize_name(p["name"]) == PROJECT_NAME)
        target.setdefault("dependencies", []).append({"name": extra_pkg})
    elif attachment == "transitive":
        target = next(p for p in lock["package"] if normalize_name(p["name"]) == "typer")
        target.setdefault("dependencies", []).append({"name": extra_pkg})
    else:
        target = next(p for p in lock["package"] if normalize_name(p["name"]) == "pikepdf")
        target.setdefault("dependencies", []).append(
            {"name": extra_pkg, "marker": "sys_platform == 'win32'"}
        )

    with pytest.raises(AssertionError, match=re.escape(extra_pkg)):
        assert_runtime_inventory_covers_lock(lock, inventory)


def _synthetic_bumped_version(current: str) -> str:
    """Derive a distinct synthetic version from ``current`` that never equals it."""
    parts = current.split(".")
    for index in range(len(parts) - 1, -1, -1):
        if parts[index].isdigit():
            bumped = list(parts)
            bumped[index] = str(int(parts[index]) + 1)
            candidate = ".".join(bumped)
            assert candidate != current
            return candidate
    return f"999999.{current}"


@pytest.mark.parametrize("pkg_name", ["pikepdf", "pypdfium2", "lxml"])
def test_synthetic_runtime_version_bump_fails_naming_package_and_versions(pkg_name: str):
    """Negative case: bumping a runtime package version fails with both versions and guidance."""
    lock = copy.deepcopy(_load_lock())
    inventory = INVENTORY_FILE.read_text(encoding="utf-8")

    entry = next(p for p in lock["package"] if normalize_name(p["name"]) == pkg_name)
    old_version = entry["version"]
    bumped_version = _synthetic_bumped_version(old_version)
    assert old_version != bumped_version
    entry["version"] = bumped_version

    with pytest.raises(AssertionError) as caught:
        assert_runtime_inventory_covers_lock(lock, inventory)

    message = str(caught.value)
    assert pkg_name in message
    assert old_version in message
    assert bumped_version in message
    assert "Re-check" in message and "not edit only the version number" in message


@pytest.mark.parametrize("pkg_name", ["aiosmtpd", "attrs"])
def test_synthetic_mail_extra_version_bump_fails_naming_package_and_versions(pkg_name: str):
    """Negative case: bumping a mail-extra package version fails with both versions and guidance."""
    lock = copy.deepcopy(_load_lock())
    inventory = INVENTORY_FILE.read_text(encoding="utf-8")

    entry = next(p for p in lock["package"] if normalize_name(p["name"]) == pkg_name)
    old_version = entry["version"]
    bumped_version = _synthetic_bumped_version(old_version)
    assert old_version != bumped_version
    entry["version"] = bumped_version

    with pytest.raises(AssertionError) as caught:
        assert_mail_extra_inventory_matches_lock(lock, inventory)

    message = str(caught.value)
    assert pkg_name in message
    assert old_version in message
    assert bumped_version in message
    assert "Re-check" in message and "not edit only the version number" in message


def test_synthetic_multi_version_lock_fork_requires_every_locked_version():
    """Multi-version [[package]] fork: missing one locked version fails; listing all passes."""
    lock = copy.deepcopy(_load_lock())
    inventory = INVENTORY_FILE.read_text(encoding="utf-8")

    existing = next(p for p in lock["package"] if normalize_name(p["name"]) == "colorama")
    first_version = existing["version"]
    second_version = _synthetic_bumped_version(first_version)
    assert first_version != second_version
    forked = copy.deepcopy(existing)
    forked["version"] = second_version
    lock["package"].append(forked)

    with pytest.raises(AssertionError) as caught:
        assert_runtime_inventory_covers_lock(lock, inventory)

    message = str(caught.value)
    assert "colorama" in message
    assert first_version in message
    assert second_version in message
    assert "not edit only the version number" in message

    updated_inventory = inventory.replace(
        f"| `colorama` | `{first_version}` |",
        f"| `colorama` | `{first_version}`, `{second_version}` |",
        1,
    )
    assert_runtime_inventory_covers_lock(lock, updated_inventory)


def test_dev_group_addition_does_not_fail_runtime_guard():
    lock = copy.deepcopy(_load_lock())
    inventory = INVENTORY_FILE.read_text(encoding="utf-8")

    dev_only_pkg = "synthetic-dev-only-tool"
    lock["package"].append({"name": dev_only_pkg, "version": "0.1.0"})
    root = next(p for p in lock["package"] if normalize_name(p["name"]) == PROJECT_NAME)
    root.setdefault("dev-dependencies", {}).setdefault("dev", []).append({"name": dev_only_pkg})

    assert_runtime_inventory_covers_lock(lock, inventory)


def test_duplicate_inventory_row_is_rejected():
    inventory = INVENTORY_FILE.read_text(encoding="utf-8")
    current = documented_versions_in_section(inventory, RUNTIME_HEADING)["pikepdf"][0]
    synthetic = _synthetic_bumped_version(current)
    duplicated = inventory.replace(
        "| `pikepdf` |",
        f"| `pikepdf` | `{synthetic}` | Direct | `MPL-2.0` | dup |\n| `pikepdf` |",
        1,
    )
    with pytest.raises(AssertionError, match="Duplicate package entries.*pikepdf"):
        documented_packages_in_section(duplicated, RUNTIME_HEADING)


def test_malformed_version_cell_is_rejected():
    inventory = INVENTORY_FILE.read_text(encoding="utf-8")
    # Strip the backticks from pikepdf's version cell, whatever the locked version is.
    malformed, count = re.subn(
        r"\| `pikepdf` \| `([^`|]+)` \|", r"| `pikepdf` | \1 |", inventory, count=1
    )
    assert count == 1
    with pytest.raises(AssertionError, match="Invalid Locked version cell.*pikepdf"):
        documented_versions_in_section(malformed, RUNTIME_HEADING)
