"""Deployed-mount acceptance probes do not reconcile or publish scan receipts."""

import errno
import json
import os

import pytest
import test_promote as helpers
from typer.testing import CliRunner

from iceshelf_capture import fs_linux
from iceshelf_capture.cli import app
from iceshelf_capture.intake_snapshot import identity_of
from iceshelf_capture.models_intake import is_in_progress_name
from iceshelf_capture.promote import Promoter
from iceshelf_capture.promote_check import PAIRS, check

roots = helpers.roots


def invoke(roots):
    staging, spool, state = roots
    return CliRunner().invoke(
        app, ["promote", str(staging), str(spool), "--state", str(state), "--check"]
    )


def assert_clean(roots):
    staging, spool, state = roots
    for directory in (staging, spool, state / "quarantine"):
        assert not list(directory.glob(".iceshelf-capture-promote-check-*"))
    assert not list((state / "receipts").iterdir())


def test_check_renames_all_pairs_without_processing_scans(roots, monkeypatch):
    staging, spool, state = roots
    scan = staging / "scan.pdf"
    scan.write_bytes(b"untouched")
    before = identity_of(scan.stat())
    real = fs_linux.rename_noreplace
    calls = []

    def observe(src, dst, *, src_dir_fd, dst_dir_fd):
        assert src == dst and src.startswith(".iceshelf-capture-promote-check-")
        assert is_in_progress_name(src)
        assert os.stat(src, dir_fd=src_dir_fd).st_size > 0
        calls.append(
            (os.readlink(f"/proc/self/fd/{src_dir_fd}"), os.readlink(f"/proc/self/fd/{dst_dir_fd}"))
        )
        real(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    monkeypatch.setattr(fs_linux, "rename_noreplace", observe)
    result = invoke(roots)
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["schema_version"] == "promote-check/1" and report["ok"]
    assert report["startup"]["ok"] and report["cleanup_ok"]
    assert [(e["source"], e["target"]) for e in report["renames"]] == list(PAIRS)
    assert all(e["ok"] and e["errno"] is None for e in report["renames"])
    assert calls == [
        (str(staging), str(spool)),
        (str(spool), str(state / "quarantine")),
        (str(state / "quarantine"), str(staging)),
    ]
    assert identity_of(scan.stat()) == before
    assert scan.read_bytes() == b"untouched"
    assert_clean(roots)


@pytest.mark.parametrize("failed", range(3))
def test_check_exdev_reports_errno_and_cleans_up(roots, monkeypatch, failed):
    real = fs_linux.rename_noreplace
    calls = 0

    def fail_one(*args, **kwargs):
        nonlocal calls
        index = calls
        calls += 1
        if index == failed:
            raise OSError(errno.EXDEV, "synthetic cross-mount rename")
        return real(*args, **kwargs)

    monkeypatch.setattr(fs_linux, "rename_noreplace", fail_one)
    result = invoke(roots)
    assert result.exit_code == 1
    report = json.loads(result.stdout)
    assert not report["ok"] and report["cleanup_ok"]
    assert report["renames"][failed]["errno"] == "EXDEV"
    assert [e["ok"] for e in report["renames"]] == [i != failed for i in range(3)]
    assert calls == 3
    assert_clean(roots)


def test_check_failed_entry_cleanup_does_not_abort_remaining_pairs(roots, monkeypatch):
    rename = fs_linux.rename_noreplace
    unlink = os.unlink
    calls = 0
    failed_cleanup = False

    def fail_first_rename(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError(errno.EXDEV, "synthetic cross-mount rename")
        return rename(*args, **kwargs)

    def fail_first_cleanup(*args, **kwargs):
        nonlocal failed_cleanup
        if not failed_cleanup:
            failed_cleanup = True
            raise OSError(errno.EACCES, "synthetic cleanup failure")
        return unlink(*args, **kwargs)

    monkeypatch.setattr(fs_linux, "rename_noreplace", fail_first_rename)
    monkeypatch.setattr(os, "unlink", fail_first_cleanup)
    result = invoke(roots)
    assert result.exit_code == 1
    report = json.loads(result.stdout)
    assert report["startup"]["ok"] and not report["ok"]
    assert not report["cleanup_ok"] and failed_cleanup
    assert report["renames"][0]["errno"] == "EXDEV"
    assert report["renames"][0]["cleanup_errno"] == "EACCES"
    assert calls == 3
    assert report["renames"][1]["ok"]
    # The leftover staging probe conflicts with the final edge, but that edge
    # was still attempted and its diagnostic is retained too.
    assert report["renames"][2]["errno"] == "EEXIST"
    assert_clean(roots)


def test_check_unavailable_no_replace_is_failure(roots, monkeypatch):
    def fail(*args, **kwargs):
        raise fs_linux.RenameNoReplaceUnavailable

    monkeypatch.setattr(fs_linux, "rename_noreplace", fail)
    report = check(*roots)
    assert not report["ok"]
    assert all(e["errno"] == "ENOSYS" for e in report["renames"])
    assert_clean(roots)


def test_check_startup_lock_is_required(roots):
    with Promoter(*roots):
        result = invoke(roots)
    assert result.exit_code == 1
    report = json.loads(result.stdout)
    assert not report["startup"]["ok"]
    assert not any(e["ok"] for e in report["renames"])
    assert_clean(roots)


def test_check_does_not_recover_unrecorded_quarantine(roots):
    with Promoter(*roots):
        pass
    entry = roots[2] / "quarantine" / (helpers.ID + "-scan.pdf")
    entry.write_bytes(b"interrupted scan")
    before = identity_of(entry.stat())
    assert invoke(roots).exit_code == 0
    assert identity_of(entry.stat()) == before
    assert_clean(roots)


def test_check_invalid_layout_prints_one_json(roots):
    result = CliRunner().invoke(
        app,
        ["promote", str(roots[0]), str(roots[0]), "--state", str(roots[2]), "--check"],
    )
    assert result.exit_code == 1
    report = json.loads(result.stdout)
    assert not report["ok"] and not report["startup"]["ok"]
    assert len(report["renames"]) == 3
    assert not (roots[2] / "lock").exists()
