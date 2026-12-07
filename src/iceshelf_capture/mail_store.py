"""Durable, crash-safe handover of received PDFs into the promoter's staging directory.

A private temporary and pending record precede the verified marker and no-replace
rename. The staging directory is synced before the visible marker, digest, and receipt.
Recovery treats a remaining temporary as interrupted; otherwise visible or verified
and matching final-file evidence allows completion. Matching evidence is latched first.
The SMTP session answers 250 only after the receipt is complete.
"""

import errno
import hashlib
import json
import os
import secrets
import stat
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path

from iceshelf_capture import fs_linux
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.intake_spool import list_directory
from iceshelf_capture.intake_store import exclusive_lock, fsync_directory
from iceshelf_capture.models_mail import MailReceipt, MailRejectReason
from iceshelf_capture.promote_move import DIR_FLAGS, exists, publish, read_json
from iceshelf_capture.publication import sha256
from iceshelf_capture.resume import fault_point

# Persisted names: kept across the rename to iceshelf-capture (ADR 0006, decision 2).
TEMPORARY_PREFIX = ".spcap-mail-"
PUBLISH_PREFIX = ".spdf-"
STATE_DIRECTORIES = ("receipts", "pending", "digests")
FILE_MODE = 0o640


def new_mail_id() -> str:
    return f"ml-{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{secrets.token_hex(8)}"


def staging_name(identifier: str) -> str:
    return f"mail-{identifier.removeprefix('ml-')}.pdf"


def temporary_name(identifier: str) -> str:
    return TEMPORARY_PREFIX + identifier.removeprefix("ml-")


def resolve_roots(staging: Path, state: Path) -> tuple[Path, Path]:
    try:
        roots = tuple(path.resolve(strict=True) for path in (staging, state))
        if not all(path.is_dir() for path in roots):
            raise OSError
    except (OSError, RuntimeError):
        raise CaptureError("Staging and state must be existing directories.") from None
    left, right = roots
    if left == right or left in right.parents or right in left.parents:
        raise CaptureError("Mail staging and state must be distinct and not nested.")
    return left, right


def _unlink(name: str, directory: int) -> bool:
    try:
        os.unlink(name, dir_fd=directory)
    except FileNotFoundError:
        return False
    return True


def _matches_bytes(descriptor: int, size: int, digest: str) -> bool:
    os.lseek(descriptor, 0, os.SEEK_SET)
    hasher = hashlib.sha256()
    remaining = size + 1
    while remaining:
        chunk = os.read(descriptor, min(remaining, 1024 * 1024))
        if not chunk:
            break
        hasher.update(chunk)
        remaining -= len(chunk)
    return remaining == 1 and hasher.hexdigest() == digest


class MailStore:
    """Hold the state lock and directory descriptors for one receiver process."""

    def __init__(self, staging: Path, state: Path):
        self.roots = resolve_roots(staging, state)
        self.stack = ExitStack()
        self.recovered: list[MailReceipt] = []

    def __enter__(self):
        try:
            staging, state = self.roots
            self.stack.enter_context(
                exclusive_lock(state / "lock", "Another mail receiver holds this state.")
            )
            self.staging = self._open(staging)
            try:
                os.mkdir(".spcap-mail-private", 0o700, dir_fd=self.staging)
                fsync_directory(self.staging)
            except FileExistsError:
                pass
            self.private = self._open(".spcap-mail-private", self.staging)
            info = os.fstat(self.private)
            if info.st_uid != os.geteuid() or info.st_mode & 0o777 != 0o700:
                raise CaptureError("Mail temporary directory must be private.")
            self.state = self._open(state)
            for name in STATE_DIRECTORIES:
                try:
                    os.mkdir(name, 0o700, dir_fd=self.state)
                except FileExistsError:
                    pass
            self.receipts, self.pending, self.digests = (
                self._open(name, self.state) for name in STATE_DIRECTORIES
            )
            fsync_directory(self.state)
            self.recovered = self.recover()
            return self
        except OSError:
            self.stack.close()
            raise CaptureError("Cannot open the mail state layout safely.") from None
        except BaseException:
            self.stack.close()
            raise

    def __exit__(self, *exc_info):
        self.stack.close()

    def _open(self, path: Path | str, parent: int | None = None) -> int:
        descriptor = os.open(path, DIR_FLAGS, dir_fd=parent)
        self.stack.callback(os.close, descriptor)
        return descriptor

    def reject(
        self, reason: MailRejectReason, *, message_bytes: int, client_ip: str
    ) -> MailReceipt:
        receipt = MailReceipt(
            id=new_mail_id(),
            state="rejected",
            reason=reason,
            client_ip=client_ip,
            message_bytes=message_bytes,
        )
        self._publish(self.receipts, f"{receipt.id}.json", receipt.model_dump(mode="json"))
        return receipt

    def deliver(self, pdf: bytes, *, message_bytes: int, client_ip: str) -> MailReceipt:
        """Make the PDF durable under its final staging name, then publish the receipt."""
        # An earlier delivery in this process may have failed after its rename; resolve it
        # first, so its digest marker exists before this message is checked against it.
        if self._unresolved():
            self.recovered.extend(self.recover())
        digest = sha256(pdf)
        identifier = new_mail_id()
        fields = {
            "id": identifier,
            "client_ip": client_ip,
            "message_bytes": message_bytes,
            "pdf_bytes": len(pdf),
            "sha256": digest,
        }
        if exists(self.digests, digest):
            # A resend after a lost 250 carries identical bytes; a new scan never does.
            original = json.loads(read_json(self.digests, digest))["id"]
            receipt = MailReceipt(state="duplicate", duplicate_of=original, **fields)
            self._publish(self.receipts, f"{identifier}.json", receipt.model_dump(mode="json"))
            return receipt
        final = staging_name(identifier)
        receipt = MailReceipt(state="accepted", staging_name=final, **fields)
        temporary = temporary_name(identifier)
        descriptor = None
        keep_pending = False
        try:
            descriptor = self._write_temporary(temporary, pdf)
            identity = os.fstat(descriptor)
            fault_point("mail-after-temporary")
            self._publish(self.pending, f"{identifier}.json", receipt.model_dump(mode="json"))
            fault_point("mail-after-pending")
            try:
                current = os.stat(temporary, dir_fd=self.private, follow_symlinks=False)
                if (current.st_dev, current.st_ino) != (identity.st_dev, identity.st_ino):
                    raise CaptureError("Mail temporary was replaced.")
                if not _matches_bytes(descriptor, len(pdf), digest):
                    raise CaptureError("Mail temporary contents changed.")
                # Close the writer before rename, but keep the inode pinned for the final check.
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
                read_fd = os.open(temporary, flags, dir_fd=self.private)
                try:
                    current = os.fstat(read_fd)
                    if (current.st_dev, current.st_ino) != (identity.st_dev, identity.st_ino):
                        raise CaptureError("Mail temporary was replaced.")
                except BaseException:
                    os.close(read_fd)
                    raise
                old, descriptor = descriptor, read_fd
                os.close(old)
            except OSError:
                raise CaptureError("Cannot verify mail temporary.") from None
            self._publish(self.pending, f"{identifier}.verified", {})
            self._rename(temporary, final)
            keep_pending = True
            try:
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
                final_fd = os.open(final, flags, dir_fd=self.staging)
                try:
                    current = os.fstat(final_fd)
                    if (
                        not stat.S_ISREG(current.st_mode)
                        or (current.st_dev, current.st_ino) != (identity.st_dev, identity.st_ino)
                        or current.st_size != len(pdf)
                        or not _matches_bytes(final_fd, len(pdf), digest)
                        or os.fstat(final_fd).st_size != len(pdf)
                    ):
                        raise CaptureError("Published mail temporary was replaced or changed.")
                finally:
                    os.close(final_fd)
            except (OSError, CaptureError):
                try:
                    if _unlink(final, self.staging):
                        fsync_directory(self.staging)
                    keep_pending = False
                except OSError:
                    pass
                raise CaptureError("Cannot verify published mail temporary.") from None
            fsync_directory(self.staging)
            self._publish(self.pending, f"{identifier}.visible", {})
        except Exception:
            if not keep_pending:
                self._discard(identifier)
            raise
        finally:
            if descriptor is not None:
                os.close(descriptor)
        # The rename happened: from here on a failure keeps the pending record, and recovery
        # (at the next delivery or start) completes the receipt instead of discarding it.
        fault_point("mail-after-rename")
        self._complete(receipt)
        return receipt

    def _rename(self, temporary: str, final: str) -> None:
        """Publish without replacing an existing staging name."""
        try:
            fs_linux.rename_noreplace(
                temporary, final, src_dir_fd=self.private, dst_dir_fd=self.staging
            )
        except (fs_linux.RenameNoReplaceUnavailable, OSError):
            raise CaptureError("Mail handover needs a no-replace rename in staging.") from None

    def _unresolved(self) -> bool:
        return any(
            not name.startswith(".") and name.endswith(".json")
            for name in list_directory(self.pending)
        )

    def _write_temporary(self, name: str, data: bytes) -> int:
        flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        descriptor = os.open(name, flags, FILE_MODE, dir_fd=self.private)
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(descriptor, view) :]
            os.fsync(descriptor)
            fsync_directory(self.private)
            return descriptor
        except BaseException:
            os.close(descriptor)
            raise

    def _publish(self, directory: int, name: str, value: dict) -> None:
        if not exists(directory, name):
            publish(directory, name, value)

    def _complete(self, receipt: MailReceipt) -> None:
        assert receipt.sha256 is not None
        self._publish(self.digests, receipt.sha256, {"id": receipt.id})
        fault_point("mail-before-receipt")
        self._publish(self.receipts, f"{receipt.id}.json", receipt.model_dump(mode="json"))
        self._remove_pending(receipt.id)

    def _remove_pending(self, identifier: str) -> None:
        if _unlink(f"{identifier}.json", self.pending):
            fsync_directory(self.pending)
        for suffix in ("verified", "visible"):
            _unlink(f"{identifier}.{suffix}", self.pending)
        fsync_directory(self.pending)

    def _discard(self, identifier: str) -> None:
        """Drop the pending record before the file, so recovery never sees a false rename."""
        try:
            self._remove_pending(identifier)
            if _unlink(temporary_name(identifier), self.private):
                fsync_directory(self.private)
        except OSError:
            pass  # startup recovery removes what is left

    def _matches_final(self, receipt: MailReceipt) -> bool:
        if receipt.staging_name != staging_name(receipt.id) or receipt.pdf_bytes is None:
            return False
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        try:
            descriptor = os.open(receipt.staging_name, flags, dir_fd=self.staging)
            try:
                info = os.fstat(descriptor)
                if not stat.S_ISREG(info.st_mode) or info.st_size != receipt.pdf_bytes:
                    return False
                remaining = receipt.pdf_bytes
                digest = hashlib.sha256()
                while remaining:
                    data = os.read(descriptor, min(remaining, 1024 * 1024))
                    if not data:
                        return False
                    digest.update(data)
                    remaining -= len(data)
                return os.fstat(descriptor).st_size == receipt.pdf_bytes and (
                    digest.hexdigest() == receipt.sha256
                )
            finally:
                os.close(descriptor)
        except FileNotFoundError:
            return False
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                return False
            raise

    def recover(self) -> list[MailReceipt]:
        receipts = []
        for name in sorted(list_directory(self.pending)):
            if name.startswith(PUBLISH_PREFIX) or not name.endswith(".json"):
                continue
            pending = MailReceipt.model_validate_json(read_json(self.pending, name))
            values = pending.model_dump() | {"recovered": True}
            visible = exists(self.pending, f"{pending.id}.visible")
            temporary = exists(self.private, temporary_name(pending.id))
            verified = exists(self.pending, f"{pending.id}.verified")
            matching = not temporary and not visible and verified and self._matches_final(pending)
            if temporary or not (visible or matching):
                if verified and not temporary and not visible and not matching:
                    _unlink(staging_name(pending.id), self.staging)
                    fsync_directory(self.staging)
                values |= {"state": "interrupted", "staging_name": None}
                receipt = MailReceipt.model_validate(values)
                self._publish(self.receipts, name, receipt.model_dump(mode="json"))
                self._discard(pending.id)
            else:
                # Publication is evidenced; sync before latching it or claiming a receipt.
                fsync_directory(self.staging)
                if matching:
                    self._publish(self.pending, f"{pending.id}.visible", {})
                receipt = MailReceipt.model_validate(values)
                self._complete(receipt)
            receipts.append(receipt)
        for name in list_directory(self.pending):
            if name.endswith((".verified", ".visible")):
                identifier = name.rsplit(".", 1)[0]
                if not exists(self.pending, f"{identifier}.json"):
                    _unlink(name, self.pending)
        for directory in (self.pending, self.receipts, self.digests):
            for name in list_directory(directory):
                if name.startswith(PUBLISH_PREFIX):
                    _unlink(name, directory)
            fsync_directory(directory)
        # Leave temporaries with pending records for another recovery attempt.
        for name in list_directory(self.private):
            identifier = "ml-" + name.removeprefix(TEMPORARY_PREFIX)
            if name.startswith(TEMPORARY_PREFIX) and not exists(self.pending, f"{identifier}.json"):
                _unlink(name, self.private)
        fsync_directory(self.private)
        return receipts
