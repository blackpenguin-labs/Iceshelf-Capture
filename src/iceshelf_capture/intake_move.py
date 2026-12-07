"""Move a secured source into acknowledged/<id> without ever deleting an unsecured file.

Preferred path: ``renameat2(RENAME_NOREPLACE)`` moves the entry atomically; the moved inode is
then compared with the snapshot and put back if a producer swapped in a replacement.

Fallback (no RENAME_NOREPLACE, for example CIFS or NFS spools): link the source into
acknowledged/<id>, then atomically take whatever sits at the spool name by renaming it to the
hidden, per-intake ``.spcap-moving-<id>``. Only a hidden entry that is a second name of an inode
already safe in acknowledged/<id> is unlinked; a replacement is linked back (no clobber). A
crash in between leaves the hidden name, which the next round settles the same way.
"""

import os

from iceshelf_capture import fs_linux
from iceshelf_capture.intake_snapshot import Blocked, Deferral
from iceshelf_capture.intake_spool import Delivery
from iceshelf_capture.intake_store import fsync_directory
from iceshelf_capture.models_intake import IntakeRecord

# Persisted name: kept across the rename to iceshelf-capture (ADR 0006, decision 2).
HIDDEN_PREFIX = ".spcap-moving-"
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _ids(info: os.stat_result) -> tuple[int, int]:
    return (info.st_dev, info.st_ino)


def move_source(delivery: Delivery, spool_fd: int, root_fd: int, intake_id: str) -> None:
    """Move the delivery; raises Blocked("ack_conflict") when it is not exactly the snapshot."""
    delivery.verify_for_ack(spool_fd)
    if delivery.kind == "batch":
        _move_batch(delivery, spool_fd, root_fd, intake_id)
    else:
        _move_single(delivery, spool_fd, root_fd, intake_id)
    fsync_directory(root_fd)
    fsync_directory(spool_fd)


def _put_back(src: str, dst: str, src_fd: int, dst_fd: int) -> None:
    """Undo a move that picked up a replacement; if that is impossible, leave it in place."""
    try:
        try:
            fs_linux.rename_noreplace(src, dst, src_dir_fd=src_fd, dst_dir_fd=dst_fd)
        except fs_linux.RenameNoReplaceUnavailable:
            try:
                os.stat(dst, dir_fd=dst_fd, follow_symlinks=False)
            except FileNotFoundError:
                os.rename(src, dst, src_dir_fd=src_fd, dst_dir_fd=dst_fd)
    except OSError:
        pass
    fsync_directory(src_fd)
    fsync_directory(dst_fd)


def _move_single(delivery: Delivery, spool_fd: int, root_fd: int, intake_id: str) -> None:
    name = delivery.spool_name
    expected = delivery.snapshots.sources[0].identity[:2]
    try:
        os.mkdir(intake_id, 0o700, dir_fd=root_fd)
    except FileExistsError:
        pass
    target = os.open(intake_id, _DIR_FLAGS, dir_fd=root_fd)
    try:
        try:
            fs_linux.rename_noreplace(name, name, src_dir_fd=spool_fd, dst_dir_fd=target)
        except fs_linux.RenameNoReplaceUnavailable:
            _link_and_retire(name, spool_fd, root_fd, target, intake_id, expected)
            return
        if _ids(os.stat(name, dir_fd=target, follow_symlinks=False)) != expected:
            _put_back(name, name, target, spool_fd)
            raise Blocked("ack_conflict")
        fsync_directory(target)
    finally:
        os.close(target)


def _link_and_retire(name, spool_fd, root_fd, target, intake_id, expected) -> None:
    created = True
    try:
        os.link(name, name, src_dir_fd=spool_fd, dst_dir_fd=target, follow_symlinks=False)
    except FileExistsError:
        created = False
    if _ids(os.stat(name, dir_fd=target, follow_symlinks=False)) != expected:
        if created:  # we linked a replacement: drop our own link, the spool name is untouched
            os.unlink(name, dir_fd=target)
        raise Blocked("ack_conflict")
    fsync_directory(target)
    fsync_directory(root_fd)
    retire_source(spool_fd, name, intake_id, expected)


def retire_source(spool_fd: int, name: str, intake_id: str, expected) -> None:
    """Take the spool name away atomically, then drop it only if it is the safe inode."""
    hidden = HIDDEN_PREFIX + intake_id
    try:
        os.stat(hidden, dir_fd=spool_fd, follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        raise Blocked("ack_conflict")  # never clobber an unsettled hidden entry
    try:
        os.rename(name, hidden, src_dir_fd=spool_fd, dst_dir_fd=spool_fd)
    except FileNotFoundError:
        return  # already gone; the inode is safe in acknowledged/
    settle_hidden(spool_fd, name, hidden, expected)


def settle_hidden(spool_fd: int, name: str, hidden: str, expected) -> None:
    """Unlink ``hidden`` if it is the inode already safe in acknowledged/; else restore it."""
    if _ids(os.stat(hidden, dir_fd=spool_fd, follow_symlinks=False)) != expected:
        try:
            os.link(hidden, name, src_dir_fd=spool_fd, dst_dir_fd=spool_fd, follow_symlinks=False)
        except OSError:  # a newer file took the name (or it cannot be linked): keep both
            raise Blocked("ack_conflict") from None
    os.unlink(hidden, dir_fd=spool_fd)
    fsync_directory(spool_fd)


def recover_hidden(spool_fd: int, root_fd: int | None, record: IntakeRecord) -> bool:
    """Settle a leftover ``.spcap-moving-<id>``; True when it must stay (reported as conflict)."""
    hidden = HIDDEN_PREFIX + record.intake_id
    try:
        os.stat(hidden, dir_fd=spool_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    expected = None
    if root_fd is not None:
        try:
            target = os.open(record.intake_id, _DIR_FLAGS, dir_fd=root_fd)
        except OSError:
            target = None
        if target is not None:
            try:
                expected = _ids(os.stat(record.spool_name, dir_fd=target, follow_symlinks=False))
            except OSError:
                pass
            finally:
                os.close(target)
    try:
        settle_hidden(spool_fd, record.spool_name, hidden, expected)
    except Blocked:
        return True
    return False


def _move_batch(delivery: Delivery, spool_fd: int, root_fd: int, intake_id: str) -> None:
    name = delivery.spool_name
    try:
        fs_linux.rename_noreplace(name, intake_id, src_dir_fd=spool_fd, dst_dir_fd=root_fd)
    except fs_linux.RenameNoReplaceUnavailable:
        # Without NOREPLACE: check, then rename. The post-rename verification below still holds.
        try:
            os.stat(intake_id, dir_fd=root_fd, follow_symlinks=False)
        except FileNotFoundError:
            os.rename(name, intake_id, src_dir_fd=spool_fd, dst_dir_fd=root_fd)
        else:
            raise Blocked("ack_conflict") from None
    # The held descriptor follows the renamed directory: it must be what now sits at the target.
    try:
        moved = os.stat(intake_id, dir_fd=root_fd, follow_symlinks=False)
        if _ids(moved) != _ids(os.fstat(delivery.batch_fd)):
            raise Blocked("ack_conflict")
        delivery.verify_contents()
    except (Deferral, OSError):
        _put_back(intake_id, name, root_fd, spool_fd)
        raise Blocked("ack_conflict") from None
