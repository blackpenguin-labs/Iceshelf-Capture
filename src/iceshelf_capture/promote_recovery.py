"""Receipt-bound evidence checks for interrupted scanner handover."""

import errno
import os
import re
import stat
from collections.abc import Callable

from iceshelf_capture.errors import CaptureError
from iceshelf_capture.intake_snapshot import identity_of
from iceshelf_capture.intake_store import fsync_directory, hash_descriptor, hash_file
from iceshelf_capture.models_intake import ACKNOWLEDGED_DIR, INTAKE_ID_PATTERN
from iceshelf_capture.models_promote import PromoteReceipt
from iceshelf_capture.publication import canonical_json

_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
# A symlink (ELOOP), a non-directory opened as one (ENOTDIR), or a socket (ENXIO).
_WRONG_TYPE = {errno.ELOOP, errno.ENOTDIR, errno.ENXIO}
DIFFERS = "Interrupted promotion differs from inspected bytes."


def open_entry(directory: int, name: str, flags: int, message: str) -> int:
    """Open without following links; an entry of the wrong type raises `message`, not OSError."""
    try:
        return os.open(name, flags, dir_fd=directory)
    except OSError as error:
        if error.errno in _WRONG_TYPE:
            raise CaptureError(message) from None
        raise


def holds_inspected_bytes(target: int, record: PromoteReceipt) -> bool:
    """Identity and bytes from one open file that still has the batch file's name (#9).

    Two lookups by name let a writer replace the file between the identity check and the hash.
    """
    name = record.staging_name
    descriptor = open_entry(target, name, _READ_FLAGS, DIFFERS)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or identity_of(info)[:2] != record.identity[:2]:
            return False
        try:
            hashed = hash_descriptor(descriptor, limit=record.size_bytes)
            current = os.stat(name, dir_fd=target, follow_symlinks=False)
        except (CaptureError, FileNotFoundError):
            return False
        return (
            hashed == (record.sha256, record.size_bytes)
            and identity_of(os.fstat(descriptor)) == identity_of(info)
            and identity_of(current) == identity_of(info)
        )
    finally:
        os.close(descriptor)


def matches_source(directory: int, name: str, record: PromoteReceipt) -> bool:
    """Require the inspected original, not a same-name replacement or absence."""
    if not record.sha256:
        return False
    try:
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        return (
            stat.S_ISREG(info.st_mode)
            and info.st_nlink == 1
            and identity_of(info)[:2] == record.identity[:2]
            and hash_file(name, dir_fd=directory, limit=record.size_bytes)
            == (record.sha256, record.size_bytes)
            and identity_of(os.stat(name, dir_fd=directory, follow_symlinks=False))
            == identity_of(info)
        )
    except (CaptureError, OSError):
        return False


def unproven(directory: int, record: PromoteReceipt) -> PromoteReceipt | None:
    """The receipt for the entry actually found, unless it is the inspected original."""
    if matches_source(directory, record.staging_name, record):
        return None
    try:
        info = os.stat(record.staging_name, dir_fd=directory, follow_symlinks=False)
    except OSError:
        raise CaptureError(
            "Interrupted promotion location is unresolved; retain its receipt."
        ) from None
    current = identity_of(info)
    return record.model_copy(
        update={
            "identity": current,
            "size_bytes": current[2],
            "sha256": None,
            "page_count": None,
            "error_code": None,
        }
    )


def changed_in_place(directory: int, name: str, record: PromoteReceipt) -> tuple | None:
    """The receipt's own single-link inode whose bytes changed after inspection, if present."""
    try:
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except OSError:
        return None
    if (
        stat.S_ISREG(info.st_mode)
        and info.st_nlink == 1
        and identity_of(info)[:2] == record.identity[:2]
    ):
        return identity_of(info)
    return None


def acknowledged_batch(
    spool: int, record: PromoteReceipt, complete: Callable[[int, PromoteReceipt], None]
) -> str | None:
    """Prove the original published batch's current location, not a store-level ack status."""
    try:
        root = os.open(ACKNOWLEDGED_DIR, _DIR_FLAGS, dir_fd=spool)
    except FileNotFoundError:
        return None
    matches = []
    try:
        # Each listing uses a newly opened stream, never a consumed held descriptor.
        for name in sorted(os.listdir(root)):
            if not INTAKE_ID_PATTERN.fullmatch(name):
                continue
            try:
                target = os.open(name, _DIR_FLAGS, dir_fd=root)
            except OSError:
                # An entry that cannot be opened safely proves nothing; it stays unresolved.
                continue
            try:
                if not matches_source(target, record.staging_name, record):
                    continue
                try:
                    complete(target, record)
                except (CaptureError, OSError):
                    continue
                if (
                    identity_of(os.stat(name, dir_fd=root, follow_symlinks=False))[:2]
                    != identity_of(os.fstat(target))[:2]
                ):
                    continue
                matches.append(ACKNOWLEDGED_DIR + "/" + name)
            finally:
                os.close(target)
        fsync_directory(root)
        fsync_directory(spool)
    finally:
        os.close(root)
    if len(matches) > 1:
        raise CaptureError("Interrupted promotion location is unresolved: multiple matches.")
    return matches[0] if matches else None


def publication_residue(
    target: int, record: PromoteReceipt, listing: set[str], manifest: dict
) -> set[str]:
    """Remove only a complete staged manifest evidenced by this hidden batch's receipt."""
    temporaries = [name for name in listing if re.fullmatch(r"\.spdf-[0-9a-f]{32}", name)]
    if not temporaries:
        return listing
    if len(temporaries) != 1 or not record.sha256 or not record.page_count:
        raise CaptureError("Unproven promotion publication residue.")
    temporary = temporaries[0]
    linked = "intake.json" in listing
    expected = {record.staging_name, temporary} | ({"intake.json"} if linked else set())
    if listing != expected:
        raise CaptureError("Unexpected entries alongside publication residue.")
    try:
        descriptor = os.open(temporary, _READ_FLAGS, dir_fd=target)
    except OSError:
        raise CaptureError("Unsafe promotion publication residue.") from None
    try:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_uid != os.geteuid()
            or info.st_nlink != (2 if linked else 1)
        ):
            raise CaptureError("Unsafe promotion publication residue.")
        if linked:
            published = os.stat("intake.json", dir_fd=target, follow_symlinks=False)
            if not stat.S_ISREG(published.st_mode) or identity_of(published) != identity_of(info):
                raise CaptureError("Publication residue is not linked to the manifest.")
        data = canonical_json(manifest) + b"\n"
        if os.read(descriptor, len(data) + 1) != data:
            raise CaptureError("Publication residue differs from its receipt.")
        source = os.stat(record.staging_name, dir_fd=target, follow_symlinks=False)
        if (
            not stat.S_ISREG(source.st_mode)
            or source.st_nlink != 1
            or identity_of(source)[:2] != record.identity[:2]
            or hash_file(record.staging_name, dir_fd=target, limit=record.size_bytes)
            != (record.sha256, record.size_bytes)
            or identity_of(os.stat(record.staging_name, dir_fd=target, follow_symlinks=False))
            != identity_of(source)
        ):
            raise CaptureError("Publication residue source differs from inspected bytes.")
        current = os.stat(temporary, dir_fd=target, follow_symlinks=False)
        if (
            identity_of(os.fstat(descriptor)) != identity_of(info)
            or identity_of(current) != identity_of(info)
            or current.st_nlink != info.st_nlink
            or current.st_mode != info.st_mode
            or current.st_uid != info.st_uid
        ):
            raise CaptureError("Publication residue changed during recovery.")
        os.fsync(descriptor)
        os.unlink(temporary, dir_fd=target)
        fsync_directory(target)
    finally:
        os.close(descriptor)
    return listing - {temporary}
