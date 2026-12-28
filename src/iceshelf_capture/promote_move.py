"""Rename-only scanner handover, durable append-only receipts, and startup recovery."""

import hashlib
import os
import re
import secrets
import stat
from collections.abc import Callable
from datetime import UTC, datetime

from pydantic import ValidationError

from iceshelf_capture import fs_linux, inotify_linux
from iceshelf_capture.errors import CaptureError, IsolationCode
from iceshelf_capture.intake_snapshot import identity_of
from iceshelf_capture.intake_spool import display_name, list_directory
from iceshelf_capture.intake_store import fsync_directory, hash_file
from iceshelf_capture.models_promote import PromoteReceipt, QuarantineReason
from iceshelf_capture.promote_recovery import (
    DIFFERS,
    acknowledged_batch,
    changed_in_place,
    holds_inspected_bytes,
    matches_source,
    open_entry,
    publication_residue,
    unproven,
)
from iceshelf_capture.publication import canonical_json
from iceshelf_capture.resume import fault_point

DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


def new_id() -> str:
    return f"pr-{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{secrets.token_hex(8)}"


def quarantine_target_name(identifier: str, name: str) -> str:
    """Include the ID within NAME_MAX; receipts retain the full source name."""
    return os.fsdecode(os.fsencode(identifier + "-" + name)[:255])


def rename(src: str, dst: str, source: int, target: int) -> None:
    try:
        fs_linux.rename_noreplace(src, dst, src_dir_fd=source, dst_dir_fd=target)
    except (fs_linux.RenameNoReplaceUnavailable, OSError):
        raise CaptureError(
            "Promotion requires a successful same-filesystem no-replace rename."
        ) from None
    fsync_directory(target)
    fsync_directory(source)


def publish(directory: int, name: str, value: dict) -> None:
    """Atomically expose only complete JSON, with no replacement (including symlinks)."""
    temporary = f".spdf-{secrets.token_hex(16)}"
    descriptor = os.open(
        temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory
    )
    try:
        data = memoryview(canonical_json(value) + b"\n")
        while data:
            data = data[os.write(descriptor, data) :]
        os.fsync(descriptor)
        os.link(temporary, name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
        fsync_directory(directory)
    except OSError:
        raise CaptureError("Cannot publish promotion JSON without replacement.") from None
    finally:
        os.close(descriptor)
        os.unlink(temporary, dir_fd=directory)
        fsync_directory(directory)


def read_json(directory: int, name: str) -> bytes:
    message = "Promotion metadata must be regular files."
    descriptor = open_entry(directory, name, READ_FLAGS, message)
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise CaptureError(message)
        data = stream.read(1024 * 1024 + 1)
    if len(data) > 1024 * 1024:
        raise CaptureError("Promotion metadata exceeds its size limit.")
    return data


def exists(directory: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


class Handover:
    def __init__(
        self,
        staging: int,
        spool: int,
        receipts: int,
        quarantine: int,
        *,
        before_move: Callable[[], None] | None = None,
        after_move: Callable[[str, str, int, int, int], None] | None = None,
        restore: Callable[[str, str, tuple], bool] | None = None,
    ):
        self.staging, self.spool = staging, spool
        self.receipts, self.quarantine = receipts, quarantine
        self.before_move, self.after_move = before_move, after_move
        self.restore = restore

    def _rename(self, src: str, dst: str, source: int, target: int) -> None:
        watched = self.staging in {source, target} and self.after_move is not None
        if not watched:
            rename(src, dst, source, target)
            return
        if self.before_move is not None:
            self.before_move()
        # Watch the private, non-staging end to obtain the kernel's exact rename
        # cookie. Staging events carry no inode, so lstat(name) cannot distinguish
        # our departed inode from a genuine producer reusing its name.
        outgoing = source == self.staging
        other, name = (target, dst) if outgoing else (source, src)
        expected = inotify_linux.IN_MOVED_TO if outgoing else inotify_linux.IN_MOVED_FROM
        try:
            reader = inotify_linux.open_event_reader(f"/proc/self/fd/{other}/.")
            try:
                rename(src, dst, source, target)
                events = reader.events_with_cookies()
            finally:
                reader.close()
        except inotify_linux.InotifyUnavailable:
            raise CaptureError("Cannot observe the promoter's own rename safely.") from None
        cookies = [cookie for mask, entry, cookie in events if mask & expected and entry == name]
        if (
            len(cookies) != 1
            or not cookies[0]
            or any(mask & inotify_linux.IN_Q_OVERFLOW for mask, _, _ in events)
        ):
            raise CaptureError("Cannot identify the promoter's own rename safely.")
        self.after_move(src, dst, source, target, cookies[0])

    def receipt(self, record: PromoteReceipt) -> PromoteReceipt:
        record = record.model_copy(update={"schema_version": "promote-receipt/2"})
        publish(self.receipts, f"{record.id}.{record.state}.json", record.model_dump(mode="json"))
        return record

    def quarantine_file(
        self,
        name: str,
        identity,
        reason: QuarantineReason,
        *,
        record: PromoteReceipt | None = None,
        source: int | None = None,
        error_code: IsolationCode | None = None,
    ) -> PromoteReceipt | None:
        fresh = record is None
        if record is None:
            record = PromoteReceipt(
                id=new_id(),
                staging_name=display_name(name),
                staging_name_hex=os.fsencode(name).hex(),
                identity=identity,
                size_bytes=identity[2],
                state="quarantined",
                error_code=error_code,
            )
        target = quarantine_target_name(record.id, name)
        self._rename(name, target, self.staging if source is None else source, self.quarantine)
        fault_point("promote-after-quarantine-move")
        info = os.stat(target, dir_fd=self.quarantine, follow_symlinks=False)
        moved = identity_of(info)
        # Rename changes ctime, but not dev, inode, size, or mtime. A changed entry that is
        # not a regular file cannot be the inspected file changed in place, even on the freed
        # inode number that ext4 hands to the next new entry at once.
        changed = moved[:4] != identity[:4]
        replaced = moved[:2] != identity[:2] or (changed and not stat.S_ISREG(info.st_mode))
        if changed:
            # Only restore a replacement inode. An in-place writer still targets
            # the quarantined file, so its old completion evidence is unsafe.
            if (
                replaced
                and fresh
                and self.restore is not None
                and self.restore(name, target, moved)
            ):
                return None
            reason = "unstable"
            record = record.model_copy(
                update={
                    "identity": moved,
                    "size_bytes": moved[2],
                    "sha256": None,
                    "page_count": None,
                    "error_code": None,
                }
            )
        return self.receipt(
            record.model_copy(
                update={
                    "state": "quarantined",
                    "reason": reason,
                    "location": "quarantine/" + display_name(target),
                }
            )
        )

    @staticmethod
    def manifest(record: PromoteReceipt) -> dict:
        return {
            "schema_version": "intake/1",
            "files": [
                {
                    "name": record.staging_name,
                    "size_bytes": record.size_bytes,
                    "sha256": record.sha256,
                }
            ],
        }

    def promote(
        self, record: PromoteReceipt, check: Callable[[], None] = lambda: None
    ) -> PromoteReceipt:
        name, hidden = record.staging_name, ".spcap-promote-" + record.id
        final = "scan-" + record.id
        # Refuse a known conflict before taking the source out of staging.
        if exists(self.spool, final) or exists(self.spool, hidden):
            raise CaptureError("A promotion destination already exists.")
        check()  # the caller's last chance to refuse: from here the handover is finished
        self.receipt(record)
        fault_point("promote-after-receipt")
        os.mkdir(hidden, 0o700, dir_fd=self.spool)
        fsync_directory(self.spool)
        target = os.open(hidden, DIR_FLAGS, dir_fd=self.spool)
        try:
            self._rename(name, name, self.staging, target)
            moved = os.stat(name, dir_fd=target, follow_symlinks=False)
            # Rename changes ctime, so compare the inode and hash, not the old ctime. Only a
            # regular file is hashed: ext4 can give a swapped-in symlink the inspected file's
            # freed inode number, and opening it without following links raises ELOOP (#9).
            regular = stat.S_ISREG(moved.st_mode)
            try:
                stable = (
                    regular
                    and identity_of(moved)[:2] == record.identity[:2]
                    and hash_file(name, dir_fd=target, limit=record.size_bytes)
                    == (record.sha256, record.size_bytes)
                )
            except CaptureError:
                stable = False
            if not stable:
                self._rename(name, name, target, self.staging)
                # The receipt describes the entry actually rolled back, not the inspected bytes.
                current = identity_of(moved)
                record = record.model_copy(
                    update={
                        "identity": current,
                        "size_bytes": current[2],
                        "sha256": None,
                        "page_count": None,
                    }
                )
                if regular:
                    result = self.quarantine_file(name, current, "unstable", record=record)
                else:
                    # Like any non-regular entry in staging, it stays there and the next round
                    # blocks it; only a crash before this rollback lets recovery quarantine it.
                    result = self.receipt(
                        record.model_copy(
                            update={
                                "state": "quarantined",
                                "reason": "unstable",
                                "stayed_in_staging": True,
                            }
                        )
                    )
                os.rmdir(hidden, dir_fd=self.spool)
                fsync_directory(self.spool)
                return result
            fault_point("promote-after-move")
            publish(target, "intake.json", self.manifest(record))
            fault_point("promote-after-manifest")
            rename(hidden, final, self.spool, self.spool)
            fault_point("promote-after-publish")
            return self.receipt(record.model_copy(update={"state": "promoted", "location": final}))
        finally:
            os.close(target)

    def recover(self) -> list[PromoteReceipt]:
        """Resolve proven locations; ambiguous absence raises without a terminal receipt."""
        results = []
        names = set(list_directory(self.receipts))
        for filename in sorted(names):
            if not filename.endswith(".promoting.json"):
                continue
            identifier = filename.removesuffix(".promoting.json")
            if any(f"{identifier}.{s}.json" in names for s in ("promoted", "quarantined")):
                continue
            try:
                record = PromoteReceipt.model_validate_json(read_json(self.receipts, filename))
            except ValidationError:
                raise CaptureError("Invalid promotion receipt.") from None
            if record.id != identifier or record.state != "promoting":
                raise CaptureError("Inconsistent promotion receipt.")
            if (
                record.staging_name_hex != os.fsencode(record.staging_name).hex()
                or "/" in record.staging_name
                or record.staging_name in {".", ".."}
            ):
                raise CaptureError("Unsafe promotion receipt name.")
            try:
                results.append(self._recover(record))
            except CaptureError as error:
                if type(error) is not CaptureError:
                    raise
                # The validated, generated receipt name tells an operator which one to resolve.
                raise CaptureError(f"{error} Promotion receipt: {filename}.") from None
        results.extend(self._recover_unrecorded())
        return results

    def _recover_unrecorded(self) -> list[PromoteReceipt]:
        results = []
        for name in sorted(list_directory(self.quarantine), key=os.fsencode):
            match = re.fullmatch(r"(pr-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{16})-(.+)", name, re.DOTALL)
            if match is None:
                continue
            identifier, original = match.groups()
            if exists(self.receipts, identifier + ".quarantined.json"):
                continue
            try:
                identity, digest = self._quarantine_snapshot(name)
            except CaptureError as error:
                if type(error) is not CaptureError:
                    raise
                # The stop names the entry that an operator has to resolve.
                entry = "quarantine/" + display_name(name)
                raise CaptureError(f"{error} Quarantine entry: {entry}.") from None
            results.append(
                self.receipt(
                    PromoteReceipt(
                        id=identifier,
                        staging_name=display_name(original),
                        staging_name_hex=os.fsencode(original).hex(),
                        identity=identity,
                        sha256=digest,
                        size_bytes=identity[2],
                        state="quarantined",
                        reason="unrecorded",
                        location="quarantine/" + display_name(name),
                    )
                )
            )
        return results

    def _quarantine_snapshot(self, name: str):
        message = "An unrecorded quarantine entry must be a regular file."
        descriptor = open_entry(self.quarantine, name, READ_FLAGS, message)
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode):
                raise CaptureError(message)
            identity = identity_of(info)
            digest, total = hashlib.sha256(), 0
            # Bound to the initial file size, including scans quarantined as too_large.
            while chunk := os.read(descriptor, min(1024 * 1024, info.st_size - total + 1)):
                total += len(chunk)
                if total > info.st_size:
                    raise CaptureError("An unrecorded quarantine file changed during recovery.")
                digest.update(chunk)
            current = os.stat(name, dir_fd=self.quarantine, follow_symlinks=False)
            if (
                total != info.st_size
                or identity_of(os.fstat(descriptor)) != identity
                or identity_of(current) != identity
            ):
                raise CaptureError("An unrecorded quarantine file changed during recovery.")
            fsync_directory(self.quarantine)
            return identity, digest.hexdigest()
        finally:
            os.close(descriptor)

    def _publication_residue(self, target: int, record: PromoteReceipt) -> set[str]:
        return publication_residue(
            target, record, set(list_directory(target)), self.manifest(record)
        )

    def _recover(self, record: PromoteReceipt) -> PromoteReceipt:
        hidden, final = ".spcap-promote-" + record.id, "scan-" + record.id
        batch = "An interrupted promotion batch must be a directory."
        if exists(self.spool, final):
            target = open_entry(self.spool, final, DIR_FLAGS, batch)
            try:
                self._complete(target, record)
            finally:
                os.close(target)
            fsync_directory(self.spool)
            return self.receipt(record.model_copy(update={"state": "promoted", "location": final}))
        if exists(self.spool, hidden):
            target = open_entry(self.spool, hidden, DIR_FLAGS, batch)
            try:
                listing = self._publication_residue(target, record)
                if "intake.json" in listing:
                    self._complete(target, record)
                    rename(hidden, final, self.spool, self.spool)
                    return self.receipt(
                        record.model_copy(update={"state": "promoted", "location": final})
                    )
                if listing == {record.staging_name}:
                    # The hand-over hashes the moved file before it writes the manifest, so
                    # inode number, size and mtime prove nothing yet: ext4 can give a new
                    # entry the freed number (#9).
                    found = unproven(target, record)
                    result = self.quarantine_file(
                        record.staging_name,
                        (found or record).identity,
                        "interrupted" if found is None else "unstable",
                        record=found or record,
                        source=target,
                    )
                elif not listing:
                    result = None
                else:
                    raise CaptureError("Unexpected entries in an interrupted promotion.")
            finally:
                os.close(target)
            os.rmdir(hidden, dir_fd=self.spool)
            fsync_directory(self.spool)
            if result is not None:
                return result
        location = acknowledged_batch(self.spool, record, self._complete)
        if location is not None:
            return self.receipt(
                record.model_copy(
                    update={
                        "state": "promoted",
                        "reason": None,
                        "location": location,
                        "stayed_in_staging": False,
                    }
                )
            )
        quarantine_name = quarantine_target_name(record.id, record.staging_name)
        quarantined = matches_source(self.quarantine, quarantine_name, record)
        staged = matches_source(self.staging, record.staging_name, record)
        if not quarantined and not staged:
            return self._recover_changed(record, quarantine_name)
        location = "quarantine/" + display_name(quarantine_name) if quarantined else None
        return self.receipt(
            record.model_copy(
                update={
                    "state": "quarantined",
                    "reason": "interrupted",
                    "location": location,
                    "stayed_in_staging": not quarantined and staged,
                }
            )
        )

    def _recover_changed(self, record: PromoteReceipt, quarantine_name: str) -> PromoteReceipt:
        """The inspected inode, found with other bytes, is recorded as unstable without a hash."""
        moved = changed_in_place(self.quarantine, quarantine_name, record)
        in_staging = moved is None
        if in_staging:
            moved = changed_in_place(self.staging, record.staging_name, record)
        if moved is None:
            # No terminal receipt is published: absence is not evidence of a disposition.
            raise CaptureError("Interrupted promotion location is unresolved; retain its receipt.")
        return self.receipt(
            record.model_copy(
                update={
                    "state": "quarantined",
                    "reason": "unstable",
                    "identity": moved,
                    "size_bytes": moved[2],
                    "sha256": None,
                    "page_count": None,
                    "location": None
                    if in_staging
                    else "quarantine/" + display_name(quarantine_name),
                    "stayed_in_staging": in_staging,
                }
            )
        )

    def _complete(self, target: int, record: PromoteReceipt) -> None:
        if set(list_directory(target)) != {record.staging_name, "intake.json"}:
            raise CaptureError("Incomplete promotion batch.")
        if read_json(target, "intake.json") != canonical_json(self.manifest(record)) + b"\n":
            raise CaptureError("Promotion manifest differs from its receipt.")
        # Only a regular file is hashed, and from the descriptor whose identity was checked:
        # ext4 can give a symlink the inspected file's freed inode number (#9).
        if not holds_inspected_bytes(target, record):
            raise CaptureError(DIFFERS)
        fsync_directory(target)
