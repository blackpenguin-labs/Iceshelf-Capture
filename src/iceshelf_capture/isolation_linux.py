"""Minimal bubblewrap filesystem and namespace boundary for strict workers."""

import hashlib
import importlib.metadata
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import sysconfig
import tempfile
from collections.abc import Mapping, Sequence
from functools import cache, lru_cache
from pathlib import Path, PurePosixPath

from .errors import IsolationError
from .seccomp_linux import _ALLOW, _library

# Top-level imports only: find_spec on a dotted name would import its parent.
# Include PDFium's separate bindings/config packages and Pydantic's compiled core.
_WORKER_MODULES = (
    "iceshelf_capture",
    "pydantic",
    "pydantic_core",
    "annotated_types",
    "typing_extensions",
    "pikepdf",
    "lxml",
    "packaging",
    "PIL",
    "pypdfium2",
    "pypdfium2_cfg",
    "pypdfium2_raw",
    "zxingcpp",
)


@cache
def _worker_modules() -> tuple[str, ...]:
    # The Python bootstrap varies across the admitted Pydantic and pikepdf releases.
    # Check these imports only for releases that declare the corresponding dependency.
    modules = list(_WORKER_MODULES)
    for project, requirement, imports in (
        ("pydantic", r"typing[-_.]inspection", ("typing_inspection",)),
        ("pikepdf", "deprecated", ("deprecated", "wrapt")),
    ):
        if any(
            ";" not in entry and re.match(rf"{requirement}(?=[\s<>=!~(]|$)", entry, re.I)
            for entry in importlib.metadata.requires(project) or ()
        ):
            modules.extend(imports)
    return tuple(modules)


def _unsupported_installation() -> IsolationError:
    return IsolationError(
        "ISOLATION_UNAVAILABLE",
        "The strict worker cannot resolve the same Python packages as the caller. "
        "Install Capture and its dependencies in one virtual environment.",
        context={"worker": "unsupported_installation"},
    )


def _installation_signature() -> str:
    """Identify the installed module files and package search roots without importing them."""
    digest = hashlib.sha256()
    try:
        for name in _worker_modules():
            spec = importlib.util.find_spec(name)
            if spec is None or not spec.has_location or not spec.origin:
                raise ValueError
            origin = Path(spec.origin)
            if not origin.is_absolute() or not origin.is_file():
                raise ValueError
            digest.update(name.encode("ascii") + b"\0")
            for path in (spec.origin, *(spec.submodule_search_locations or ())):
                digest.update(os.fsencode(Path(path).resolve(strict=True)) + b"\0")
    except Exception:
        raise _unsupported_installation() from None
    return digest.hexdigest()


def _bwrap() -> str:
    executable = shutil.which("bwrap")
    if executable is None:
        raise IsolationError("ISOLATION_UNAVAILABLE")
    return executable


@cache
def _supported_flags(executable: str) -> frozenset[bytes]:
    result = subprocess.run([executable, "--help"], capture_output=True, timeout=10, check=True)
    return frozenset(result.stdout.split())


def probe() -> None:
    """Qualify the calling installation against the isolated interpreter before native work."""
    _probe(_installation_signature())


@lru_cache(maxsize=1)
def _probe(installation: str) -> None:
    """Cache success for the caller's current module origins. No host paths are reported."""
    try:
        # A unique host file outside every bind must be invisible. Use a fresh private
        # temp dir, not the caller's cwd: that may be read-only and must stay untouched.
        with (
            tempfile.TemporaryDirectory(prefix="iceshelf-capture-probe-") as directory,
            tempfile.NamedTemporaryFile(dir=directory) as sentinel,
        ):
            script = f"""
from pathlib import Path
status = Path('/proc/self/status').read_text()
assert int(status.split('CapEff:')[1].split()[0], 16) == 0
lines = Path('/proc/self/uid_map').read_text().splitlines()
mapping = [tuple(map(int, line.split())) for line in lines]
assert mapping and mapping != [(0, 0, 4294967295)]
assert not Path({sentinel.name!r}).exists()
try:
    from iceshelf_capture.isolation_linux import _installation_signature
    print(_installation_signature())
except Exception:
    print('unavailable')
"""
            result = subprocess.run(
                sandbox_command(
                    [sys.executable, "-I", "-B", "-c", script],
                    read_only_files={},
                    writable_files={},
                ),
                capture_output=True,
                timeout=10,
                check=True,
            )
            if result.stdout != (installation + "\n").encode("ascii"):
                raise _unsupported_installation()
        lib = _library()
        ctx = lib.seccomp_init(_ALLOW)
        if not ctx:
            raise IsolationError("ISOLATION_UNAVAILABLE")
        lib.seccomp_release(ctx)
    except IsolationError:
        raise
    except Exception:
        raise IsolationError("ISOLATION_UNAVAILABLE") from None


def runtime_paths() -> tuple[Path, ...]:
    """Read-only interpreter/package paths, never a whole home or repository.

    The resolved base prefix contains the stdlib and uv-managed interpreter. The
    venv needs only its executable, pyvenv.cfg and site-packages, not its root.
    Editable installs need the package directory, not the source/repository root.
    System libraries are added by sandbox_command, independently of Python.
    """
    paths = {Path(sys.base_prefix).resolve(), Path(sys.executable).resolve().parent.parent}
    paths.update(Path(sysconfig.get_path(key)).resolve() for key in ("purelib", "platlib"))
    if sys.prefix != sys.base_prefix:
        paths.update({Path(sys.executable).absolute(), Path(sys.prefix) / "pyvenv.cfg"})
    spec = importlib.util.find_spec("iceshelf_capture")
    if spec and spec.submodule_search_locations:
        paths.update(Path(p).resolve() for p in spec.submodule_search_locations)
    # Use lexical containment: the venv executable's *destination* must survive
    # even though its symlink source resolves into an already-bound base prefix.
    return tuple(sorted(p for p in paths if not any(q in p.parents for q in paths)))


def sandbox_command(
    argv: Sequence[str],
    *,
    read_only_files: Mapping[Path, str],
    writable_files: Mapping[Path, str],
) -> list[str]:
    """Run argv in new namespaces, with a cleared environment and per-file jobs.

    Targets must be canonical absolute paths beneath /job; directories, missing
    files, duplicate targets and traversal are rejected with ValueError. Only
    explicit output files are ordinary writable storage; /dev and /proc are
    private kernel interfaces and carry no writable storage of their own
    (/dev is mounted read-only, like the synthetic root). Parents of bound
    paths may exist as initially empty synthetic read-only directories, populated
    only to reach binds; host contents outside the binds remain invisible and
    unwritable.
    """
    targets: set[str] = set()
    binds: list[str] = []
    for flag, files in (("--ro-bind", read_only_files), ("--bind", writable_files)):
        for host, target in files.items():
            path = PurePosixPath(target)
            if (
                not path.is_absolute()
                or len(path.parts) < 3
                or path.parts[1] != "job"
                or ".." in path.parts
                or str(path) != target
                or target in targets
                or any(path in PurePosixPath(t).parents for t in targets)
                or any(PurePosixPath(t) in path.parents for t in targets)
            ):
                raise ValueError("Invalid or duplicate sandbox file target")
            if not Path(host).is_file():
                raise ValueError("Sandbox source must be an existing file")
            targets.add(target)
            binds.extend((flag, str(Path(host).resolve()), target))
    try:
        executable = _bwrap()
        required = {b"--cap-drop", b"--disable-userns", b"--assert-userns-disabled"}
        if not required.issubset(_supported_flags(executable)):
            raise IsolationError("ISOLATION_UNAVAILABLE")
        command = [
            executable,
            "--unshare-all",
            "--unshare-user",
            "--disable-userns",
            "--assert-userns-disabled",
            "--die-with-parent",
            "--new-session",
            "--clearenv",
            "--setenv",
            "LANG",
            "C.UTF-8",
            "--setenv",
            "PYTHONDONTWRITEBYTECODE",
            "1",
        ]
        paths = {Path("/usr"), *runtime_paths()}
        # On merged-/usr hosts these are links; on other hosts bind real dirs.
        for name in ("lib", "lib64", "bin", "sbin"):
            path = Path("/") / name
            if path.is_symlink():
                command.extend(("--symlink", str(path.readlink()), str(path)))
            elif path.is_dir():
                paths.add(path)
        for path in sorted(paths):
            if not any(parent in path.parents for parent in paths):
                if path.is_symlink():
                    # Preserve interpreter identity so Python locates its real
                    # stdlib, rather than pyvenv.cfg's possibly aliased uv home.
                    command.extend(("--symlink", str(path.resolve()), str(path)))
                else:
                    command.extend(("--ro-bind", str(path), str(path)))
        command.extend(
            (
                "--proc",
                "/proc",
                "--dev",
                "/dev",
                "--chdir",
                "/",
                "--dir",
                "/job",
                *binds,
                "--remount-ro",
                "/",
                # --dev is a separate writable tmpfs that the root remount
                # above does not cover: remount it read-only as well, or workers
                # could create undeclared ordinary files under /dev (issue #103).
                # Bind targets are always beneath /job, so nothing under /dev is
                # shadowed; device nodes stay openable for reading and writing.
                "--remount-ro",
                "/dev",
            )
        )
        command.extend(("--cap-drop", "ALL"))
        return [*command, "--", *argv]
    except Exception:
        raise IsolationError("ISOLATION_UNAVAILABLE") from None
