"""Exercise no-replace renames on the deployed mounts without reconciling scans."""

import errno
import os
import secrets
from pathlib import Path

from iceshelf_capture import fs_linux
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.intake_store import fsync_directory
from iceshelf_capture.promote import Promoter

PAIRS = (("staging", "spool"), ("spool", "quarantine"), ("quarantine", "staging"))


def _errno(exc: OSError) -> str:
    return errno.errorcode.get(exc.errno, "EIO")


def _probe(promoter: Promoter, entries: list[dict]) -> bool:
    directories = {
        "staging": promoter.staging,
        "spool": promoter.spool,
        "quarantine": promoter.handover.quarantine,
    }
    # Both intake and the promoter ignore dot names, even when a probe is left
    # behind by SIGKILL. Exclusive creation and no-replace renames protect others.
    name = ".iceshelf-capture-promote-check-" + secrets.token_hex(16)
    owned: set[int] = set()
    cleanup_ok = True
    try:
        for entry in entries:
            source, target = directories[entry["source"]], directories[entry["target"]]
            try:
                if source not in owned:
                    descriptor = os.open(
                        name,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                        0o600,
                        dir_fd=source,
                    )
                    owned.add(source)
                    try:
                        os.write(descriptor, b"iceshelf-capture rename probe\n")
                        os.fsync(descriptor)
                    finally:
                        os.close(descriptor)
                    fsync_directory(source)
                fs_linux.rename_noreplace(name, name, src_dir_fd=source, dst_dir_fd=target)
                owned.remove(source)
                owned.add(target)
                fsync_directory(target)
                fsync_directory(source)
                entry["ok"] = True
            except fs_linux.RenameNoReplaceUnavailable:
                entry["errno"] = "ENOSYS"
            except OSError as exc:
                entry["errno"] = _errno(exc)
            finally:
                # A failed edge must not prevent testing the remaining mounts.
                if not entry["ok"]:
                    for directory in tuple(owned):
                        try:
                            os.unlink(name, dir_fd=directory)
                            owned.remove(directory)
                            fsync_directory(directory)
                        except OSError as exc:
                            cleanup_ok = False
                            entry["cleanup_errno"] = _errno(exc)
    finally:
        for directory in tuple(owned):
            try:
                os.unlink(name, dir_fd=directory)
                fsync_directory(directory)
            except OSError:
                cleanup_ok = False
    return cleanup_ok


def check(staging: Path, spool: Path, state: Path) -> dict:
    entries = [
        {"source": source, "target": target, "ok": False, "errno": None} for source, target in PAIRS
    ]
    report = {
        "schema_version": "promote-check/1",
        "ok": False,
        "startup": {"ok": False, "errno": None},
        "renames": entries,
        "cleanup_ok": True,
    }
    try:
        # Hold the usual lock/descriptors/watch and run the usual layout checks,
        # but never recover receipts or take startup files out of staging.
        with Promoter(staging, spool, state, recover=False) as promoter:
            report["startup"]["ok"] = True
            report["cleanup_ok"] = _probe(promoter, entries)
    except CaptureError:
        report["error"] = "Promotion startup checks failed."
    except OSError as exc:
        report["error"] = _errno(exc)
    report["ok"] = (
        "error" not in report
        and report["startup"]["ok"]
        and report["cleanup_ok"]
        and all(entry["ok"] for entry in entries)
    )
    return report
