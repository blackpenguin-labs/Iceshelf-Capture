"""A quarantine rollback must not preserve completion across an inotify overflow."""

import pytest
import test_promote as helpers
from test_promote_placeholder import put

from iceshelf_capture import inotify_linux as ino
from iceshelf_capture.promote import Promoter

roots = helpers.roots


def test_overflow_inside_restore_discards_departed_close(roots, source, monkeypatch):
    with Promoter(*roots, quiet=0) as promoter:
        put(roots[0], b"")
        before = promoter.handover.before_move
        restore = promoter.handover.restore
        swapped = False

        def swap():
            nonlocal swapped
            if not swapped:
                swapped = True
                put(roots[0], source.read_bytes())
            before()

        def overflow_in_restore(name, target, moved):
            assert promoter.departed[name].state == "closed"
            read = promoter.reader.events_with_cookies
            injected = False

            def events():
                nonlocal injected
                queued = read()
                if not injected:
                    injected = True
                    return [(ino.IN_Q_OVERFLOW, "", 0), *queued]
                return queued

            with monkeypatch.context() as patch:
                patch.setattr(promoter.reader, "events_with_cookies", events)
                assert restore(name, target, moved)
            assert injected and name not in promoter.completion.files
            assert name not in promoter.departed
            return True

        monkeypatch.setattr(promoter.handover, "before_move", swap)
        monkeypatch.setattr(promoter.handover, "restore", overflow_in_restore)
        report = promoter.round()
        assert report.waiting == ("scan.pdf",) and not report.promoted
        assert not report.quarantined
        (receipt,) = promoter.round().quarantined
        assert receipt.reason == "unobserved_close"
        assert (roots[2] / receipt.location).read_bytes() == source.read_bytes()
        assert not list(roots[1].iterdir())


@pytest.mark.parametrize("during_rollback", [False, True])
def test_placeholder_rollback_overflow_drops_completion(
    roots, source, monkeypatch, during_rollback
):
    with Promoter(*roots, quiet=0) as promoter:
        put(roots[0], b"")
        before = promoter.handover.before_move
        read = promoter.reader.events_with_cookies
        calls = 0

        def swap_and_overflow():
            nonlocal calls
            calls += 1
            if calls == 1:
                put(roots[0], source.read_bytes())
            before()
            if calls == (2 if during_rollback else 1):
                monkeypatch.setattr(
                    promoter.reader, "events_with_cookies", lambda: [(ino.IN_Q_OVERFLOW, "", 0)]
                )
                before()
                monkeypatch.setattr(promoter.reader, "events_with_cookies", read)

        monkeypatch.setattr(promoter.handover, "before_move", swap_and_overflow)
        assert not promoter.round().quarantined
        (receipt,) = promoter.round().quarantined
        assert receipt.reason == "unobserved_close"
        assert (roots[2] / receipt.location).read_bytes() == source.read_bytes()
