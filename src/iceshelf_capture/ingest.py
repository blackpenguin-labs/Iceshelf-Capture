"""One reconciliation round over a spool: secure deliveries, then acknowledge them (S2b).

Order per round, under the store lock and the spool lock: remove leftovers, finish
acknowledgements interrupted by a crash, snapshot and secure every complete delivery (record
before move), then move the source to ``acknowledged/<intake-id>`` and publish the ack.
"""

import errno
import math
import os
import stat
import time
from pathlib import Path

from iceshelf_capture.errors import CaptureError
from iceshelf_capture.intake_move import HIDDEN_PREFIX, move_source, recover_hidden, retire_source
from iceshelf_capture.intake_snapshot import Blocked, Deferral, Waiting
from iceshelf_capture.intake_spool import (
    MAX_MANIFEST_BYTES,
    Delivery,
    SpoolEntry,
    classify_spool,
    display_name,
    list_directory,
    open_delivery,
)
from iceshelf_capture.intake_store import (
    SPOOL_LOCK_NAME,
    IntakeStore,
    exclusive_lock,
    fsync_directory,
    hash_file,
    resolve_roots,
)
from iceshelf_capture.models_intake import (
    ACKNOWLEDGED_DIR,
    INTAKE_ID_PATTERN,
    MARKER_NAME,
    BlockedEntry,
    IngestReport,
    IntakeEvent,
    IntakeFile,
    IntakeRecord,
    WaitingEntry,
)
from iceshelf_capture.resume import fault_point

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def ingest_once(
    spool: Path, store: Path, *, min_age: float = 5.0, group_read: bool = False
) -> IngestReport:
    """Run one full reconciliation round; safe to repeat, interrupt, and run after a crash."""
    if not math.isfinite(min_age) or min_age < 0:
        raise CaptureError("The minimum age must be a non-negative number of seconds.")
    spool_path, store_path = resolve_roots(spool, store)
    intake_store = IntakeStore.create(store_path, group_read=group_read)
    with (
        intake_store.lock(),
        exclusive_lock(spool_path / SPOOL_LOCK_NAME, "Another ingester holds this spool."),
    ):
        spool_fd = os.open(spool_path, _DIR_FLAGS)
        try:
            return _Round(spool_fd, intake_store, int(min_age * 1e9)).run()
        finally:
            os.close(spool_fd)


class _Round:
    def __init__(self, spool_fd: int, store: IntakeStore, min_age_ns: int):
        self.spool_fd = spool_fd
        self.store = store
        self.min_age_ns = min_age_ns
        self.now_ns = time.time_ns()
        self.ack_root_fd: int | None = None
        self.secured: list[IntakeEvent] = []
        self.acknowledged: list[IntakeEvent] = []
        self.waiting: list[WaitingEntry] = []
        self.blocked: list[BlockedEntry] = []
        self.claimed: set[str] = set()
        self.pending: list[IntakeRecord] = []

    def run(self) -> IngestReport:
        try:
            self.store.cleanup()
            self._check_ack_root()
            self._recover()
            self.pending = self.store.unacknowledged()
            for entry in classify_spool(self.spool_fd):
                self._deliver(entry)
        finally:
            if self.ack_root_fd is not None:
                os.close(self.ack_root_fd)
        return IngestReport(
            secured=tuple(self.secured),
            acknowledged=tuple(self.acknowledged),
            waiting=tuple(self.waiting),
            blocked=tuple(self.blocked),
            unacknowledged=self.store.unacknowledged_ids(),
        )

    # -- step 2: an earlier round moved the source but crashed before publishing the ack ----

    def _check_ack_root(self) -> None:
        try:
            info = os.stat(ACKNOWLEDGED_DIR, dir_fd=self.spool_fd, follow_symlinks=False)
        except FileNotFoundError:
            return
        if not stat.S_ISDIR(info.st_mode):
            raise CaptureError("The spool entry 'acknowledged' must be a directory.")

    def _ack_root(self) -> int:
        if self.ack_root_fd is None:
            try:
                os.mkdir(ACKNOWLEDGED_DIR, 0o700, dir_fd=self.spool_fd)
            except FileExistsError:
                pass
            self.ack_root_fd = os.open(ACKNOWLEDGED_DIR, _DIR_FLAGS, dir_fd=self.spool_fd)
        return self.ack_root_fd

    def _recover(self) -> None:
        try:
            root = self._ack_root_if_present()
        except FileNotFoundError:
            root = None
        self._settle_hidden_entries(root)
        pending = self.store.unacknowledged()
        if not pending or root is None:
            return
        for record in pending:
            if self._moved(root, record):
                self.store.publish_ack(record.intake_id)
                self.acknowledged.append(
                    IntakeEvent(intake_id=record.intake_id, source=display_name(record.spool_name))
                )

    def _ack_root_if_present(self) -> int:
        if self.ack_root_fd is None:
            self.ack_root_fd = os.open(ACKNOWLEDGED_DIR, _DIR_FLAGS, dir_fd=self.spool_fd)
        return self.ack_root_fd

    def _settle_hidden_entries(self, root: int | None) -> None:
        """Leftover ``.spcap-moving-<id>`` (fallback move interrupted); never delete blindly."""
        for name in sorted(list_directory(self.spool_fd)):
            intake_id = name.removeprefix(HIDDEN_PREFIX)
            if intake_id == name or not INTAKE_ID_PATTERN.fullmatch(intake_id):
                continue
            if not (self.store.intakes / f"{intake_id}.json").exists():
                continue  # not ours to judge
            record = self.store.record(intake_id)
            if record.kind == "single" and recover_hidden(self.spool_fd, root, record):
                source = display_name(record.spool_name)
                self.blocked.append(BlockedEntry(source=source, reason="ack_conflict"))

    def _moved(self, root: int, record: IntakeRecord) -> bool:
        """True when acknowledged/<id> holds every recorded file with matching size and hash."""
        try:
            target = os.open(record.intake_id, _DIR_FLAGS, dir_fd=root)
        except OSError as exc:
            if exc.errno in {errno.ENOENT, errno.ENOTDIR, errno.ELOOP}:
                return False
            raise
        try:
            try:
                for item in record.files:
                    found = hash_file(item.name, dir_fd=target, limit=item.size_bytes)
                    if found != (item.sha256, item.size_bytes):
                        return False
                if record.marker_sha256 is not None:
                    found = hash_file(MARKER_NAME, dir_fd=target, limit=MAX_MANIFEST_BYTES)
                    if found[0] != record.marker_sha256:
                        return False
            except (OSError, CaptureError):
                return False
            if record.kind == "single":
                self._finish_single_move(record, target)
            # The ack may only follow a durable move.
            for descriptor in (target, root, self.spool_fd):
                fsync_directory(descriptor)
            return True
        finally:
            os.close(target)

    def _finish_single_move(self, record: IntakeRecord, target: int) -> None:
        """Crash between link and removal: retire the source if it is the file already moved."""
        name = record.spool_name
        try:
            source = os.stat(name, dir_fd=self.spool_fd, follow_symlinks=False)
        except FileNotFoundError:
            return
        moved = os.stat(name, dir_fd=target, follow_symlinks=False)
        if (source.st_dev, source.st_ino) == (moved.st_dev, moved.st_ino):
            fsync_directory(target)
            try:
                retire_source(self.spool_fd, name, record.intake_id, (moved.st_dev, moved.st_ino))
            except Blocked:
                source_name = display_name(name)
                self.blocked.append(BlockedEntry(source=source_name, reason="ack_conflict"))

    # -- step 3 and 4: secure, then acknowledge -------------------------------------------

    def _deliver(self, entry: SpoolEntry) -> None:
        source = display_name(entry.name)
        if entry.state == "blocked":
            self.blocked.append(BlockedEntry(source=source, reason=entry.reason))
            return
        try:
            with open_delivery(
                self.spool_fd,
                entry,
                self.store.staging,
                min_age_ns=self.min_age_ns,
                now_ns=self.now_ns,
                file_mode=self.store.file_mode,
            ) as delivery:
                record = self._secure(delivery)
                self.secured.append(IntakeEvent(intake_id=record.intake_id, source=source))
                try:
                    self._move(delivery, record.intake_id)
                except Deferral:
                    self.blocked.append(BlockedEntry(source=source, reason="ack_conflict"))
                    return
                fault_point("ingest-after-move")
                self.store.publish_ack(record.intake_id)
                self.acknowledged.append(IntakeEvent(intake_id=record.intake_id, source=source))
        except Waiting as exc:
            self.waiting.append(WaitingEntry(source=source, reason=exc.reason))
        except Blocked as exc:
            self.blocked.append(BlockedEntry(source=source, reason=exc.reason))

    def _secure(self, delivery: Delivery) -> IntakeRecord:
        """Publish originals, then reuse a matching unacknowledged record or publish a new one."""
        store = self.store
        for snapshot in ([delivery.marker] if delivery.marker else []) + delivery.files:
            store.publish_original(snapshot.staged, snapshot.sha256, snapshot.size_bytes)
        fault_point("ingest-after-original")
        marker = None if delivery.marker is None else delivery.marker.sha256
        pairs = [(s.name, s.sha256) for s in delivery.files]
        for record in self.pending:
            if (
                record.intake_id not in self.claimed
                and (record.kind, record.spool_name, record.marker_sha256)
                == (delivery.kind, delivery.spool_name, marker)
                and [(f.name, f.sha256) for f in record.files] == pairs
            ):
                self.claimed.add(record.intake_id)
                return record
        files = [
            IntakeFile(
                position=position,
                name=s.name,
                sha256=s.sha256,
                size_bytes=s.size_bytes,
                media_type=s.media_type,
            )
            for position, s in enumerate(delivery.files, start=1)
        ]
        record = store.new_record(delivery.kind, delivery.spool_name, marker, files)
        store.publish_record(record)
        fault_point("ingest-after-record")
        return record

    def _move(self, delivery: Delivery, intake_id: str) -> None:
        """Move the source into acknowledged/<id> without clobbering; Deferral on conflict."""
        try:
            move_source(delivery, self.spool_fd, self._ack_root(), intake_id)
        except Deferral:
            raise Blocked("ack_conflict") from None
        except OSError as exc:
            if exc.errno in {errno.EEXIST, errno.ENOTEMPTY, errno.ENOENT, errno.ENOTDIR}:
                raise Blocked("ack_conflict") from None
            raise
