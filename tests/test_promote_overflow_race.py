"""Overflow pruning must not mistake a raced pathname for a withdrawn occurrence."""

import pytest
import test_promote as helpers
from test_promote_overflow_obligations import late_overflow, overflow_once

from iceshelf_capture import inotify_linux as ino
from iceshelf_capture import promote
from iceshelf_capture.promote import Promoter

roots = helpers.roots


@pytest.mark.parametrize("mode", ["strict", "limits-only"])
@pytest.mark.parametrize("repeat", ["none", "before", "during"])
@pytest.mark.parametrize("replace", [False, True])
def test_rename_between_listing_and_stat(roots, source, monkeypatch, repeat, replace, mode):
    staging, spool, state = roots
    data = source.read_bytes()
    with Promoter(*roots, quiet=0, mode=mode) as promoter:
        first = late_overflow(promoter, staging, data, monkeypatch)
        read = promoter.reader.events_with_cookies
        if repeat == "before":
            overflow_once(promoter, monkeypatch)
        uncertain = set(promoter.completion.unobserved)
        real_list = promote.list_directory
        injected = False
        overflow_pending = False

        def rename_after_listing(directory):
            nonlocal injected, overflow_pending
            names = real_list(directory)
            if directory == promoter.staging and not injected:
                assert "late.pdf" in names
                (staging / "late.pdf").rename(staging / "renamed.pdf")
                if replace:
                    (staging / "late.pdf").write_bytes(data)
                injected = True
                overflow_pending = repeat == "during"
            return names

        def events():
            nonlocal overflow_pending
            queued = read()
            if overflow_pending:
                overflow_pending = False
                return [(ino.IN_Q_OVERFLOW, "", 0), *queued]
            return queued

        with monkeypatch.context() as patch:
            patch.setattr(promote, "list_directory", rename_after_listing)
            patch.setattr(promoter.reader, "events_with_cookies", events)
            intervening = promoter.round()
        reports = [first, intervening, promoter.round(), promoter.round()]
        assert injected
        assert not any(
            r.identity[:2] in uncertain for report in reports for r in report.promoted
        ), "Overflow occurrence was promoted after a listing/stat rename race"
        receipts = [
            r for report in reports for r in report.quarantined if r.identity[:2] in uncertain
        ]
        (receipt,) = receipts
        assert receipt.reason == "unobserved_close"
        assert receipt.staging_name == "renamed.pdf"
        assert (state / receipt.location).read_bytes() == data
        assert len(list((state / "receipts").glob(f"{receipt.id}.*.json"))) == 1
        assert promoter.overflows == 1 + (repeat != "none")
        assert not list(spool.rglob("renamed.pdf"))
        if not replace:
            assert not list(spool.iterdir())
        # A replacement is valid unless it was itself present at the repeated overflow.
        replacements = [r for report in reports for r in report.promoted]
        if replace and repeat != "during":
            (replacement,) = replacements
            assert replacement.staging_name == "late.pdf"
            assert (spool / replacement.location / "late.pdf").read_bytes() == data
        else:
            assert not replacements
        assert len(list((state / "receipts").glob("*.quarantined.json"))) == sum(
            len(report.quarantined) for report in reports
        )
        on_disk = list((state / "receipts").glob("*.json"))
        batches = list(spool.iterdir())
        assert len(batches) == len(replacements)
        for _ in range(2):
            later = promoter.round()
            assert not later.promoted and not later.quarantined
        assert list((state / "receipts").glob("*.json")) == on_disk
        assert list(spool.iterdir()) == batches
        (staging / "valid.pdf").write_bytes(data)
        valid_report = promoter.round()
        (valid,) = valid_report.promoted
        assert not valid_report.quarantined
        assert (spool / valid.location / "valid.pdf").read_bytes() == data
        on_disk = list((state / "receipts").glob("*.json"))
        batches = list(spool.iterdir())
        later = promoter.round()
        assert not later.promoted and not later.quarantined
        assert list((state / "receipts").glob("*.json")) == on_disk
        assert list(spool.iterdir()) == batches


@pytest.mark.parametrize("mode", ["strict", "limits-only"])
def test_rename_during_overflow_rescan(roots, source, monkeypatch, mode):
    staging, spool, state = roots
    data = source.read_bytes()
    with Promoter(*roots, quiet=0, mode=mode) as promoter:
        (staging / "late.pdf").write_bytes(data)
        read = promoter.reader.events_with_cookies
        read()  # Simulate arrival events lost to the overflow.
        real_list = promote.list_directory
        armed = True
        overflow_pending = True

        def rename_after_listing(directory):
            nonlocal armed
            names = real_list(directory)
            if directory == promoter.staging and armed and "late.pdf" in names:
                armed = False
                (staging / "late.pdf").rename(staging / "renamed.pdf")
            return names

        def events():
            nonlocal overflow_pending
            queued = read()
            if overflow_pending:
                overflow_pending = False
                return [(ino.IN_Q_OVERFLOW, "", 0), *queued]
            return queued

        with monkeypatch.context() as patch:
            patch.setattr(promote, "list_directory", rename_after_listing)
            patch.setattr(promoter.reader, "events_with_cookies", events)
            promoter.events()
        assert not armed
        reports = [promoter.round(), promoter.round()]
        promoted = [r.staging_name for report in reports for r in report.promoted]
        assert not promoted, "occurrence present at the overflow was promoted"
        (receipt,) = [r for report in reports for r in report.quarantined]
        assert (receipt.staging_name, receipt.reason) == ("renamed.pdf", "unobserved_close")
        assert (state / receipt.location).read_bytes() == data
        assert len(list((state / "receipts").glob("*.json"))) == 1
        assert not list(spool.iterdir())
        for _ in range(2):
            later = promoter.round()
            assert not later.promoted and not later.quarantined
        assert len(list((state / "receipts").glob("*.json"))) == 1
        (staging / "valid.pdf").write_bytes(data)
        valid_report = promoter.round()
        (valid,) = valid_report.promoted
        assert not valid_report.quarantined
        assert (spool / valid.location / "valid.pdf").read_bytes() == data
        later = promoter.round()
        assert not later.promoted and not later.quarantined
        assert len(list((state / "receipts").glob("*.json"))) == 3
        assert len(list((state / "receipts").glob(f"{receipt.id}.*.json"))) == 1


@pytest.mark.parametrize("mode", ["strict", "limits-only"])
@pytest.mark.parametrize("continuous", [False, True])
def test_repeated_overflow_verification_is_bounded(roots, source, monkeypatch, mode, continuous):
    staging, spool, state = roots
    data = source.read_bytes()
    with Promoter(*roots, quiet=0, mode=mode) as promoter:
        (staging / "lost.pdf").write_bytes(data)
        read = promoter.reader.events_with_cookies
        read()
        calls = 0

        def events():
            nonlocal calls
            calls += 1
            queued = read()
            if continuous or calls <= 2:
                return [(ino.IN_Q_OVERFLOW, "", 0), *queued]
            return queued

        with monkeypatch.context() as patch:
            patch.setattr(promoter.reader, "events_with_cookies", events)
            promoter.events()
            assert calls == (4 if continuous else 3)
            assert promoter.rescan_pending == continuous
            assert promoter.overflows == (4 if continuous else 2)
            report = promoter.round()
            assert not report.promoted
            (receipt,) = report.quarantined
            assert receipt.reason == "unobserved_close"
            assert (state / receipt.location).read_bytes() == data
            assert promoter.rescan_pending == continuous
        promoter.events()
        assert not promoter.rescan_pending
        assert not list(spool.iterdir())
        assert len(list((state / "receipts").glob("*.json"))) == 1
        (staging / "valid.pdf").write_bytes(data)
        (valid,) = promoter.round().promoted
        assert (spool / valid.location / "valid.pdf").read_bytes() == data
        later = promoter.round()
        assert not later.promoted and not later.quarantined
        assert len(list((state / "receipts").glob("*.json"))) == 3
        assert len(list((state / "receipts").glob(f"{receipt.id}.*.json"))) == 1


def test_missing_stat_keeps_rescan_pending(roots, source, monkeypatch):
    staging, spool, state = roots
    data = source.read_bytes()
    with Promoter(*roots, quiet=0, mode="limits-only") as promoter:
        (staging / "lost.pdf").write_bytes(data)
        read = promoter.reader.events_with_cookies
        read()
        real_stat = promote.os.stat
        calls = 0
        overflow_pending = True

        def missing_stat(path, *args, **kwargs):
            nonlocal calls
            if path == "lost.pdf" and kwargs.get("dir_fd") == promoter.staging:
                calls += 1
                raise FileNotFoundError
            return real_stat(path, *args, **kwargs)

        def events():
            nonlocal overflow_pending
            queued = read()
            if overflow_pending:
                overflow_pending = False
                return [(ino.IN_Q_OVERFLOW, "", 0), *queued]
            return queued

        with monkeypatch.context() as patch:
            patch.setattr(promote.os, "stat", missing_stat)
            patch.setattr(promoter.reader, "events_with_cookies", events)
            promoter.events()
        assert calls == 3
        assert promoter.namespace_changes == 1
        assert promoter.rescan_pending
        report = promoter.round()
        assert not promoter.rescan_pending
        assert not report.promoted
        (receipt,) = report.quarantined
        assert receipt.reason == "unobserved_close"
        assert (state / receipt.location).read_bytes() == data
        assert not list(spool.iterdir())


@pytest.mark.parametrize("mode", ["strict", "limits-only"])
@pytest.mark.parametrize("during_inspection", [False, True])
def test_pending_rescan_waits_for_promotion(roots, source, monkeypatch, mode, during_inspection):
    staging, spool, state = roots
    data = source.read_bytes()
    with Promoter(*roots, quiet=0, mode=mode) as promoter:
        (staging / "valid.pdf").write_bytes(data)
        promoter.events()
        inspect = promote.worker_runner.inventory_snapshot_result

        def pending_inspection(*args, **kwargs):
            result = inspect(*args, **kwargs)
            promoter.rescan_pending = True
            return result

        # Hold verification pending to exercise both promotion gates independently.
        with monkeypatch.context() as patch:
            patch.setattr(promoter, "events", lambda: None)
            if during_inspection:
                patch.setattr(
                    promote.worker_runner, "inventory_snapshot_result", pending_inspection
                )
            else:
                promoter.rescan_pending = True
            report = promoter.round()
            assert not report.promoted and not report.quarantined
            assert report.waiting == ("valid.pdf",)
            assert not list(spool.iterdir())
            assert not list((state / "receipts").iterdir())
        # A real quiet pass resolves pending uncertainty without permanently blocking work.
        report = promoter.round()
        assert not promoter.rescan_pending
        assert not report.promoted
        assert [r.reason for r in report.quarantined] == ["unobserved_close"]
        (staging / "later.pdf").write_bytes(data)
        (valid,) = promoter.round().promoted
        assert (spool / valid.location / "later.pdf").read_bytes() == data
