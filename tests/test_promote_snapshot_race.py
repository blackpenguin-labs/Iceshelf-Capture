"""Staging snapshot open races stay scoped to the affected entry."""

import errno
import os

import pytest

from iceshelf_capture.promote import Promoter

pytest_plugins = ("tests.test_promote",)


def test_symlink_swap_during_snapshot_does_not_abort_round(roots, source, monkeypatch, tmp_path):
    staging, spool, _ = roots
    target = tmp_path / "target.pdf"
    target.write_bytes(b"untouched")
    with Promoter(*roots, quiet=0, max_consecutive_failures=1) as promoter:
        (staging / "a.pdf").write_bytes(source.read_bytes())
        (staging / "b.pdf").write_bytes(source.read_bytes())
        snapshot = promoter._snapshot

        def swap(name, identity):
            if name == "a.pdf":
                (staging / name).unlink()
                (staging / name).symlink_to(target)
            return snapshot(name, identity)

        monkeypatch.setattr(promoter, "_snapshot", swap)
        report = promoter.round()
        assert [item.staging_name for item in report.promoted] == ["b.pdf"]
        assert not report.quarantined
        assert promoter.consecutive_failures == 0
        assert (staging / "a.pdf").is_symlink()
        assert target.read_bytes() == b"untouched"
        assert len(list(spool.iterdir())) == 1


def test_symlink_left_in_staging_is_blocked_on_the_next_round(roots, source, monkeypatch, tmp_path):
    staging, spool, _ = roots
    target = tmp_path / "target.pdf"
    target.write_bytes(b"untouched")
    with Promoter(*roots, quiet=0) as promoter:
        (staging / "a.pdf").write_bytes(source.read_bytes())
        snapshot = promoter._snapshot

        def swap(name, identity):
            (staging / name).unlink()
            (staging / name).symlink_to(target)
            return snapshot(name, identity)

        monkeypatch.setattr(promoter, "_snapshot", swap)
        first = promoter.round()
        assert first.waiting == ("a.pdf",) and not first.quarantined
        monkeypatch.setattr(promoter, "_snapshot", snapshot)
        second = promoter.round()
        assert second.blocked == ("a.pdf",) and not second.quarantined and not second.promoted
        assert (staging / "a.pdf").is_symlink()
        assert target.read_bytes() == b"untouched"
        assert not list(spool.iterdir())


def test_snapshot_other_open_error_propagates(roots, source, monkeypatch):
    staging, _, _ = roots
    with Promoter(*roots, quiet=0) as promoter:
        (staging / "a.pdf").write_bytes(source.read_bytes())
        real_open = os.open

        def denied(path, flags, *args, **kwargs):
            if path == "a.pdf" and kwargs.get("dir_fd") == promoter.staging:
                raise OSError(errno.EACCES, "denied")
            return real_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(os, "open", denied)
        with pytest.raises(OSError) as error:
            promoter.round()
        assert error.value.errno == errno.EACCES
