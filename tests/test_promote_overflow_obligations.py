"""Deterministic overflow injection, not kernel-queue saturation testing."""

import os

import pytest
import test_promote as helpers

from iceshelf_capture import inotify_linux as ino
from iceshelf_capture.promote import Promoter

roots = helpers.roots


def late_overflow(promoter, staging, data, monkeypatch):
    """Create a real arrival after the round listing, then inject overflow before its close."""
    (staging / "first.pdf").write_bytes(data)
    read = promoter.reader.events_with_cookies
    calls = 0

    def events():
        nonlocal calls
        calls += 1
        if calls == 2:
            (staging / "late.pdf").write_bytes(data)
            return [(ino.IN_Q_OVERFLOW, "", 0), *read()]
        return read()

    with monkeypatch.context() as patch:
        patch.setattr(promoter.reader, "events_with_cookies", events)
        first = promoter.round()
    assert promoter.overflows == 1
    assert (staging / "late.pdf").exists()
    assert [r.reason for r in first.quarantined] == ["unobserved_close"]
    assert not first.promoted
    return first


def overflow_once(promoter, monkeypatch):
    read = promoter.reader.events_with_cookies
    pending = True

    def events():
        nonlocal pending
        queued = read()
        if pending:
            pending = False
            return [(ino.IN_Q_OVERFLOW, "", 0), *queued]
        return queued

    with monkeypatch.context() as patch:
        patch.setattr(promoter.reader, "events_with_cookies", events)
        promoter.events()


@pytest.mark.parametrize("repeat", [False, True])
def test_cross_round_overflow_obligation_survives_queued_close(roots, source, monkeypatch, repeat):
    """Inject overflow deterministically; this is not kernel-queue saturation testing."""
    staging, spool, state = roots
    data = source.read_bytes()
    with Promoter(*roots, quiet=0) as promoter:
        late_overflow(promoter, staging, data, monkeypatch)
        if repeat:
            overflow_once(promoter, monkeypatch)
            assert promoter.overflows == 2
        second = promoter.round()
        assert not second.promoted, "Overflow arrival was laundered by a later close"
        (receipt,) = second.quarantined
        assert receipt.reason == "unobserved_close"
        assert (state / receipt.location).read_bytes() == data
        assert not list(spool.iterdir())
        assert not promoter.round().withdrawn  # Own rename cookies are not producer withdrawals.
        (staging / "late.pdf").write_bytes(data)
        (valid,) = promoter.round().promoted
        assert valid.staging_name == "late.pdf"
        assert (spool / valid.location / "late.pdf").read_bytes() == data
        assert not promoter.round().quarantined


@pytest.mark.parametrize("replacement", [False, True])
def test_disappeared_overflow_occurrence_does_not_poison_later_work(
    roots, source, monkeypatch, replacement
):
    staging, spool, state = roots
    data = source.read_bytes()
    with Promoter(*roots, quiet=0) as promoter:
        first = late_overflow(promoter, staging, data, monkeypatch)
        uncertain = set(promoter.completion.unobserved)
        old = staging / "late.pdf"
        # Retain the inode outside staging so a replacement cannot reuse it.
        departed = staging.parent / "departed.pdf"
        old.rename(departed)
        assert (departed.stat().st_dev, departed.stat().st_ino) in uncertain
        reports = [first]
        if replacement:
            old.write_bytes(data)
        else:
            empty = promoter.round()
            reports.append(empty)
            assert not empty.promoted and not empty.quarantined
            assert not promoter.completion.unobserved
            old.write_bytes(data)
        valid = promoter.round()
        reports.append(valid)
        (receipt,) = valid.promoted
        assert not valid.quarantined
        assert receipt.identity[:2] not in uncertain
        assert receipt.staging_name == "late.pdf"
        assert (spool / receipt.location / "late.pdf").read_bytes() == data
        assert departed.read_bytes() == data
        receipts = set((state / "receipts").iterdir())
        batches = set(spool.iterdir())
        for _ in range(2):
            later = promoter.round()
            reports.append(later)
            assert not later.promoted and not later.quarantined
        assert not promoter.completion.unobserved
        assert not any(
            r.identity[:2] in uncertain
            for report in reports
            for r in (*report.promoted, *report.quarantined)
        )
        assert set((state / "receipts").iterdir()) == receipts
        assert set(spool.iterdir()) == batches


def test_obligation_follows_renamed_inode(roots, source, monkeypatch):
    staging, spool, state = roots
    data = source.read_bytes()
    with Promoter(*roots, quiet=0) as promoter:
        first = late_overflow(promoter, staging, data, monkeypatch)
        uncertain = set(promoter.completion.unobserved)
        (staging / "late.pdf").rename(staging / "renamed.pdf")
        reports = [first, promoter.round(), promoter.round(), promoter.round()]
        assert not any(report.promoted for report in reports)
        (receipt,) = [
            r for report in reports for r in report.quarantined if r.identity[:2] in uncertain
        ]
        assert receipt.staging_name == "renamed.pdf"
        assert receipt.reason == "unobserved_close"
        assert (state / receipt.location).read_bytes() == data
        assert len(list((state / "receipts").glob(f"{receipt.id}.*.json"))) == 1
        assert len(list((state / "receipts").glob("*.json"))) == 2
        assert not list(spool.iterdir())


def test_obligation_follows_in_place_writes_not_queued_closes(roots, source, monkeypatch):
    staging, _, _ = roots
    data = source.read_bytes()
    with Promoter(*roots, quiet=0) as promoter:
        late_overflow(promoter, staging, data, monkeypatch)
        path = staging / "late.pdf"
        inode = path.stat().st_ino
        path.write_bytes(data + b"\n")
        os.utime(path, None)
        assert path.stat().st_ino == inode
        report = promoter.round()
        assert not report.promoted
        assert [r.reason for r in report.quarantined] == ["unobserved_close"]
