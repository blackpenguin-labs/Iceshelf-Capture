"""Write-once observation blobs and the bounded artifact-index/1 contract.

Writers must hold the run's writer_lock for both put and append, including orphan cleanup.
Constructing a store, reading it, and inspecting it never creates files.
"""

import hashlib
import os
import stat
import tempfile
from pathlib import Path
from typing import Literal

from pydantic import Field, ValidationError

from iceshelf_capture.errors import CaptureError, ErrorCode
from iceshelf_capture.journal import LOCK_NAME, Sha256
from iceshelf_capture.models import Record

MAX_BLOB_BYTES = 256 * 1024 * 1024
MAX_INDEX_BYTES = 4 * 1024 * 1024


class ArtifactKey(Record):
    input_sha256: Sha256
    page_number: int = Field(gt=0)
    operation: str = Field(min_length=1, max_length=128)
    engine_version: str = Field(min_length=1, max_length=128)
    params_digest: Sha256


class ArtifactEntry(Record):
    schema_version: Literal["artifact-index/1"] = "artifact-index/1"
    key: ArtifactKey
    sha256: Sha256
    size_bytes: int = Field(ge=0, le=MAX_BLOB_BYTES)


def _read(path: Path, limit: int, *, too_large: ErrorCode = "REJECTED") -> bytes:
    """Read a regular file of at most ``limit`` bytes; ``too_large`` is the code of the bound."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise CaptureError("Artifact must be a regular file.")
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise OversizedArtifact(f"Artifact exceeds the {limit} byte limit.", code=too_large)
    return data


class OversizedArtifact(CaptureError):
    """A stored file that is larger than the store ever writes it."""


class DamagedArtifact(CaptureError):
    """A stored blob whose bytes no longer match the digest it is named after."""


class ArtifactStore:
    def __init__(self, output_dir: Path):
        self.path = output_dir / ".spcap" / "artifacts"

    def _safe_directory(self) -> None:
        if self.path.parent.is_symlink() or self.path.is_symlink():
            raise CaptureError("Artifact directory must not be a symlink.")

    def put(self, data: bytes) -> str:
        if len(data) > MAX_BLOB_BYTES:
            raise CaptureError("Artifact exceeds 268435456 bytes (256 MiB maximum).")
        self._safe_directory()
        self.path.mkdir(parents=True, exist_ok=True, mode=0o700)
        for orphan in self.path.glob(".blob-*"):
            if stat.S_ISREG(orphan.lstat().st_mode):
                orphan.unlink()
        digest = hashlib.sha256(data).hexdigest()
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=self.path, prefix=".blob-", delete=False
            ) as stream:
                temporary = Path(stream.name)
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            # Read back before linking, so a storage error never lands under the digest name.
            if self._sha256_of(temporary, len(data)) != digest:
                raise CaptureError("Artifact read-back hash mismatch.")
            try:
                os.link(temporary, self.path / digest)
            except FileExistsError:
                if self.get(digest) != data:
                    raise CaptureError("Existing artifact does not match its hash.") from None
            self._fsync_directory()
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return digest

    @staticmethod
    def _sha256_of(path: Path, size: int) -> str:
        return hashlib.sha256(_read(path, size)).hexdigest()

    def _fsync_directory(self) -> None:
        descriptor = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def get(self, sha256: str) -> bytes | None:
        # Validate before using the digest as a path component.
        if len(sha256) != 64 or any(c not in "0123456789abcdef" for c in sha256):
            raise CaptureError("Invalid artifact SHA-256.")
        self._safe_directory()
        try:
            data = _read(self.path / sha256, MAX_BLOB_BYTES)
        except FileNotFoundError:
            return None
        except OversizedArtifact as error:
            # put() refuses such a size, so these are not the bytes the name stands for.
            raise DamagedArtifact(str(error)) from None
        except PermissionError:
            raise
        except OSError:
            raise CaptureError("Artifact cannot be read safely.") from None
        if hashlib.sha256(data).hexdigest() != sha256:
            raise DamagedArtifact("Artifact hash mismatch.")
        return data

    def entries(self) -> tuple[ArtifactEntry, ...]:
        self._safe_directory()
        try:
            data = _read(self.path / "index.jsonl", MAX_INDEX_BYTES)
        except FileNotFoundError:
            return ()
        except PermissionError:
            raise
        except OSError:
            raise CaptureError("Artifact index cannot be read safely.") from None
        if data and not data.endswith(b"\n"):
            data = data[: data.rfind(b"\n") + 1]
        try:
            return tuple(ArtifactEntry.model_validate_json(line) for line in data.splitlines())
        except ValidationError:
            raise CaptureError("Artifact index is invalid.") from None

    def append(self, key: ArtifactKey, sha256: str) -> None:
        """Index an existing verified blob; caller holds the run writer lock."""
        data = self.get(sha256)
        if data is None:
            raise CaptureError("Cannot index a missing artifact.")
        entry = ArtifactEntry(key=key, sha256=sha256, size_bytes=len(data))
        self.entries()  # Reject an already corrupt index rather than extending it.
        line = entry.model_dump_json().encode() + b"\n"
        index = self.path / "index.jsonl"
        descriptor = os.open(
            index, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NONBLOCK | os.O_NOFOLLOW, 0o600
        )
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode):
                raise CaptureError("Artifact index must be a regular file.")
            if info.st_nlink != 1:
                raise CaptureError("Artifact index must have exactly one link.")
            existing = os.read(descriptor, MAX_INDEX_BYTES + 1)
            size = existing.rfind(b"\n") + 1
            if size + len(line) > MAX_INDEX_BYTES:
                raise CaptureError("Artifact index exceeds 4194304 bytes (4 MiB maximum).")
            # Discard a crash-torn tail before appending another complete record.
            os.ftruncate(descriptor, size)
            try:
                if os.write(descriptor, line) != len(line):
                    raise CaptureError("Artifact index append was incomplete.")
                os.fsync(descriptor)
            except BaseException:
                os.ftruncate(descriptor, size)
                os.fsync(descriptor)
                raise
        finally:
            os.close(descriptor)
        self._fsync_directory()

    def lookup(self, key: ArtifactKey) -> str | None:
        for entry in reversed(self.entries()):
            if entry.key == key:
                try:
                    data = self.get(entry.sha256)
                except CaptureError:
                    return None
                return entry.sha256 if data is not None and len(data) == entry.size_bytes else None
        return None

    def inspect(self) -> tuple[int, tuple[str, ...]]:
        """Count all index records and list missing/invalid blobs (unique hashes)."""
        entries = self.entries()
        missing = set()
        for entry in entries:
            try:
                data = self.get(entry.sha256)
                if data is None or len(data) != entry.size_bytes:
                    missing.add(entry.sha256)
            except CaptureError:
                missing.add(entry.sha256)
        return len(entries), tuple(sorted(missing))


def unexpected_control_entry(output_dir: Path) -> bool:
    """Whether the control directory holds anything Capture did not put there (read-only).

    Status blocks on it and resume refuses it. An unreadable artifact index raises.
    """
    control = output_dir / ".spcap"
    if control.is_symlink() or not control.is_dir():
        return True
    store = ArtifactStore(output_dir)
    if store.path.exists():
        allowed_blobs = {entry.sha256 for entry in store.entries()} | {"index.jsonl"}
        if any(
            not stat.S_ISREG(p.lstat().st_mode)
            or (p.name not in allowed_blobs and not p.name.startswith(".blob-"))
            for p in store.path.iterdir()
        ):
            return True
    return any(
        p.name not in {"journal.jsonl", LOCK_NAME, "artifacts"}
        or (p.name != "artifacts" and not stat.S_ISREG(p.lstat().st_mode))
        or p.is_symlink()
        for p in control.iterdir()
    )
