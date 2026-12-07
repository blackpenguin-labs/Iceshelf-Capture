"""Synthetic spool fixtures and real-process helpers for intake tests."""

import json
import os
import subprocess
import sys
from pathlib import Path

from iceshelf_capture.ingest import ingest_once
from iceshelf_capture.publication import sha256

LAUNCHER = Path(__file__).with_name("resume_launcher.py")
PDF = b"%PDF-1.4\n% synthetic intake fixture\n"


def make_dirs(tmp_path: Path) -> tuple[Path, Path]:
    spool = tmp_path / "spool"
    spool.mkdir()
    return spool, tmp_path / "store"


def put(spool: Path, name: str, data: bytes = PDF) -> Path:
    """Deliver a file the way a compliant producer does: write elsewhere, then rename."""
    staging = spool.parent / "producer-staging"
    staging.mkdir(exist_ok=True)
    temporary = staging / name
    temporary.write_bytes(data)
    destination = spool / name
    os.rename(temporary, destination)
    return destination


def put_batch(
    spool: Path,
    name: str,
    files: dict[str, bytes],
    *,
    manifest: dict | bytes | None = None,
    marker: bool = True,
) -> Path:
    directory = spool / name
    directory.mkdir()
    for file_name, data in files.items():
        (directory / file_name).write_bytes(data)
    if marker:
        if manifest is None:
            manifest = {
                "schema_version": "intake/1",
                "files": [{"name": file_name} for file_name in files],
            }
        data = manifest if isinstance(manifest, bytes) else json.dumps(manifest).encode()
        (directory / "intake.json").write_bytes(data)
    return directory


def ingest(spool: Path, store: Path, **options):
    options.setdefault("min_age", 0.0)
    return ingest_once(spool, store, **options)


def run_cli(spool: Path, store: Path, *, fault: str | None = None, command: str = "ingest"):
    """Run ``iceshelf-capture ingest`` in a real process through the test-only fault launcher."""
    env = dict(os.environ)
    env.pop("ICESHELF_CAPTURE_FAULT_POINT", None)
    if fault:
        env["ICESHELF_CAPTURE_FAULT_POINT"] = fault
    arguments = [command, str(spool), "--store", str(store), "--min-age", "0"]
    return subprocess.run(
        [sys.executable, str(LAUNCHER), *arguments],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def store_files(store: Path, directory: str) -> list[str]:
    return sorted(p.name for p in (store / directory).iterdir())


def original(store: Path, data: bytes) -> bytes:
    return (store / "originals" / sha256(data)).read_bytes()
