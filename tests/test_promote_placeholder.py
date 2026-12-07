"""Synthetic mod_dav_fs placeholder replacement and quarantine races."""

import os

import pytest
import test_promote as helpers

from iceshelf_capture import promote_move
from iceshelf_capture.intake_snapshot import identity_of
from iceshelf_capture.promote import Promoter

roots = helpers.roots
clock = helpers.clock
QUIET = 0.04


def put(staging, data):
    temporary = staging / ".davfs.tmp-synthetic"
    temporary.write_bytes(data)
    os.replace(temporary, staging / "scan.pdf")


def quiet_round(promoter, clock):
    clock(QUIET + 0.01)
    return promoter.round()


def test_placeholder_gap_shorter_than_quiet(roots, source, clock):
    staging, spool, state = roots
    data = source.read_bytes()
    with Promoter(*roots, quiet=QUIET) as promoter:
        put(staging, b"")
        assert promoter.round().waiting
        put(staging, data)
        assert promoter.round().waiting
        report = quiet_round(promoter, clock)
        (receipt,) = report.promoted
        assert not report.quarantined
        assert (spool / receipt.location / "scan.pdf").read_bytes() == data
        assert not list((state / "quarantine").iterdir())


@pytest.mark.parametrize("placeholder,reason", [(b"", "empty"), (b"partial", "inspect_failed")])
def test_placeholder_gap_longer_than_quiet(roots, source, placeholder, reason, clock):
    staging, spool, state = roots
    with Promoter(*roots, quiet=QUIET) as promoter:
        put(staging, placeholder)
        assert promoter.round().waiting
        (receipt,) = quiet_round(promoter, clock).quarantined
        assert receipt.reason == reason
        assert (state / receipt.location).read_bytes() == placeholder
        put(staging, source.read_bytes())
        assert promoter.round().waiting
        (receipt,) = quiet_round(promoter, clock).promoted
        assert (spool / receipt.location / "scan.pdf").read_bytes() == source.read_bytes()


@pytest.mark.parametrize("late", [False, True])
def test_quarantine_swap_restores_completion_evidence(roots, source, monkeypatch, late, clock):
    staging, spool, state = roots
    with Promoter(*roots, quiet=QUIET) as promoter:
        put(staging, b"")
        promoter.round()
        original = promote_move.rename if late else promoter.handover.before_move
        swapped = False

        def swap(*args):
            nonlocal swapped
            if not swapped:
                swapped = True
                put(staging, source.read_bytes())
            return original(*args)

        if late:
            monkeypatch.setattr(promote_move, "rename", swap)
        else:
            monkeypatch.setattr(promoter.handover, "before_move", swap)
        report = quiet_round(promoter, clock)
        assert report.waiting == ("scan.pdf",)
        assert not report.quarantined and not report.promoted
        assert not list((state / "receipts").iterdir())
        assert not list((state / "quarantine").iterdir())
        assert promoter.round().waiting
        (receipt,) = quiet_round(promoter, clock).promoted
        assert (spool / receipt.location / "scan.pdf").read_bytes() == source.read_bytes()
        assert promoter.round().withdrawn == 0


@pytest.mark.parametrize("change", ["grow", "mtime"])
def test_quarantine_in_place_change_is_unstable(roots, monkeypatch, change):
    staging, spool, state = roots
    with Promoter(*roots, quiet=0) as promoter:
        put(staging, b"")
        path = staging / "scan.pdf"
        before_identity = identity_of(path.stat())
        before = promoter.handover.before_move

        def modify():
            if change == "grow":
                with path.open("ab") as stream:
                    stream.write(b"in-place upload")
            else:
                os.utime(path, ns=(before_identity[3], before_identity[3] + 1_000_000))
            before()

        monkeypatch.setattr(promoter.handover, "before_move", modify)
        (receipt,) = promoter.round().quarantined
        entry = state / receipt.location
        assert receipt.reason == "unstable"
        assert receipt.identity == identity_of(entry.stat())
        assert receipt.identity[:2] == before_identity[:2]
        assert receipt.size_bytes == (len(b"in-place upload") if change == "grow" else 0)
        assert receipt.sha256 is None and receipt.page_count is None
        assert not path.exists() and not list(spool.iterdir())


def test_lone_empty_placeholder(roots, clock):
    with Promoter(*roots, quiet=QUIET) as promoter:
        put(roots[0], b"")
        promoter.round()
        (receipt,) = quiet_round(promoter, clock).quarantined
        assert receipt.reason == "empty" and receipt.size_bytes == 0


def test_swap_with_occupied_rollback_name_is_truthful(roots, source, monkeypatch):
    staging, _, state = roots
    with Promoter(*roots, quiet=0) as promoter:
        put(staging, b"")
        original = promote_move.rename
        swapped = False

        def swap(src, dst, source_fd, target_fd):
            nonlocal swapped
            if not swapped:
                swapped = True
                put(staging, source.read_bytes())
                original(src, dst, source_fd, target_fd)
                put(staging, b"new arrival")
            else:
                original(src, dst, source_fd, target_fd)

        monkeypatch.setattr(promote_move, "rename", swap)
        (receipt,) = promoter.round().quarantined
        entry = state / receipt.location
        assert receipt.reason == "unstable"
        assert receipt.identity == identity_of(entry.stat())
        assert receipt.size_bytes == len(source.read_bytes())
        assert entry.read_bytes() == source.read_bytes()
        assert (staging / "scan.pdf").read_bytes() == b"new arrival"


@pytest.mark.parametrize("after_restore", [False, True])
def test_swap_crash_recovers_without_loss_or_duplicate(roots, source, monkeypatch, after_restore):
    staging, spool, state = roots

    class Interrupted(Exception):
        pass

    with Promoter(*roots, quiet=0) as promoter:
        put(staging, b"")
        before = promoter.handover.before_move
        swapped = False

        def swap():
            nonlocal swapped
            if not swapped:
                swapped = True
                put(staging, source.read_bytes())
            before()

        monkeypatch.setattr(promoter.handover, "before_move", swap)
        if after_restore:
            restore = promoter.handover.restore

            def crash(*args):
                assert restore(*args)
                raise Interrupted

            monkeypatch.setattr(promoter.handover, "restore", crash)
        else:

            def crash(point):
                if point == "promote-after-quarantine-move":
                    raise Interrupted

            monkeypatch.setattr(promote_move, "fault_point", crash)
        with pytest.raises(Interrupted):
            promoter.round()
    monkeypatch.undo()
    with Promoter(*roots) as promoter:
        (receipt,) = promoter.round().quarantined
        assert receipt.reason == ("unobserved_close" if after_restore else "unrecorded")
        assert receipt.identity[:2] == identity_of((state / receipt.location).stat())[:2]
    with Promoter(*roots) as promoter:
        assert not promoter.round().quarantined
    entries = list((state / "quarantine").iterdir()) + list(spool.glob("scan-*/scan.pdf"))
    assert len(entries) == 1 and entries[0].read_bytes() == source.read_bytes()
    assert not list(staging.iterdir())
