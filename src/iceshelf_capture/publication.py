"""Canonical serialization and exclusive artifact publication."""

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any


def canonical_json(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write_new_json(path: Path, value: dict[str, Any], *, mode: int | None = None) -> None:
    """Publish a complete JSON file exclusively; never replace any existing path.

    ``mode`` sets the exact permission bits (independent of the umask) before publication.
    """
    data = canonical_json(value) + b"\n"
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".spdf-", delete=False) as stream:
            temporary = Path(stream.name)
            if mode is not None:
                os.fchmod(stream.fileno(), mode)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        # Same-directory hard link gives atomic, no-clobber publication, including symlinks.
        os.link(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
