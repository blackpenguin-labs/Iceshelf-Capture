"""A swap between the round's last stat and the hand-over rename stays scoped to that entry.

A producer can replace the inspected file after the round's last stat and before
`Handover.promote` renames it out of staging (#9). The moved entry then fails the inode and
hash check, and the hand-over rolls it back. An entry that is not a regular file is never
hashed and never quarantined: it goes back to staging, where the next round blocks it, like
any other non-regular entry in staging. A regular replacement stays quarantined as `unstable`.
"""

import os

import pytest

from iceshelf_capture import promote_move
from iceshelf_capture.models_promote import PromoteReceipt
from iceshelf_capture.promote import Promoter
from iceshelf_capture.promote_move import new_id
from iceshelf_capture.publication import sha256

pytest_plugins = ("tests.test_promote",)


def symlink(path, tmp_path):
    target = tmp_path / "target.pdf"
    target.write_bytes(b"untouched")
    path.symlink_to(target)


def fifo(path, tmp_path):
    os.mkfifo(path)


def assert_back_in_staging(receipt, roots, moved):
    """The promoting receipt closes without a hash, and the entry is in staging again."""
    staging, _, state = roots
    assert receipt.state == "quarantined" and receipt.reason == "unstable"
    assert receipt.location is None and receipt.stayed_in_staging is True
    assert receipt.sha256 is None and receipt.page_count is None
    assert tuple(receipt.identity[:4]) == (
        moved.st_dev,
        moved.st_ino,
        moved.st_size,
        moved.st_mtime_ns,
    )
    assert os.stat(staging / "a.pdf", follow_symlinks=False).st_mode == moved.st_mode
    assert not list((state / "quarantine").iterdir())
    receipts = sorted(path.name for path in (state / "receipts").iterdir())
    assert f"{receipt.id}.promoting.json" in receipts
    assert f"{receipt.id}.quarantined.json" in receipts


def test_a_symlink_on_the_inspected_inode_number_goes_back_to_staging(roots, tmp_path):
    """ext4 gives a swapped-in symlink the inode number of the file it replaced.

    The record's identity is forged on the symlink's (dev, inode), so the case runs on
    filesystems that never reuse an inode number at once (btrfs, tmpfs) as well. Without the
    fix, hashing the symlink raised OSError(ELOOP) out of the hand-over and stopped the
    promoter.
    """
    staging, spool, _ = roots
    data = b"%PDF-1.7 inspected bytes\n"
    with Promoter(*roots, quiet=0) as promoter:
        symlink(staging / "a.pdf", tmp_path)
        link = os.stat(staging / "a.pdf", follow_symlinks=False)
        record = PromoteReceipt(
            id=new_id(),
            staging_name="a.pdf",
            staging_name_hex=b"a.pdf".hex(),
            identity=(link.st_dev, link.st_ino, len(data), link.st_mtime_ns, link.st_ctime_ns),
            sha256=sha256(data),
            size_bytes=len(data),
            page_count=1,
            state="promoting",
        )
        receipt = promoter.handover.promote(record)
        assert_back_in_staging(receipt, roots, link)
        assert not list(spool.iterdir())
        report = promoter.round()
        assert report.blocked == ("a.pdf",) and not report.quarantined
    with Promoter(*roots, quiet=0) as restarted:
        assert restarted.recovered == []
        report = restarted.round()
        assert report.blocked == ("a.pdf",) and not report.quarantined
    assert (tmp_path / "target.pdf").read_bytes() == b"untouched"


@pytest.mark.parametrize("make", [symlink, fifo], ids=["symlink", "fifo"])
def test_a_non_regular_swap_before_the_rename_goes_back_to_staging(
    roots, source, monkeypatch, tmp_path, make
):
    """The round goes on with the next file, whatever inode number the swap received."""
    staging, spool, _ = roots
    fault_point = promote_move.fault_point
    swapped = []

    def swap(name):
        # a.pdf is handed over first: the round sorts staging names by their bytes.
        if name == "promote-after-receipt" and not swapped:
            swapped.append(name)
            (staging / "a.pdf").unlink()
            make(staging / "a.pdf", tmp_path)
        fault_point(name)

    with Promoter(*roots, quiet=0, max_consecutive_failures=1) as promoter:
        (staging / "a.pdf").write_bytes(source.read_bytes())
        (staging / "b.pdf").write_bytes(source.read_bytes())
        monkeypatch.setattr(promote_move, "fault_point", swap)
        report = promoter.round()
        assert swapped
        (receipt,) = report.quarantined
        assert_back_in_staging(receipt, roots, os.stat(staging / "a.pdf", follow_symlinks=False))
        (promoted,) = report.promoted
        assert promoted.staging_name == "b.pdf"
        assert [path.name for path in spool.iterdir()] == [promoted.location]
        assert promoter.consecutive_failures == 0
        report = promoter.round()
        assert report.blocked == ("a.pdf",) and not report.quarantined and not report.promoted
    with Promoter(*roots, quiet=0) as restarted:
        assert restarted.recovered == []


def test_a_regular_swap_before_the_rename_stays_quarantined(roots, source, monkeypatch):
    """Contrast: a regular replacement is quarantined as `unstable` with its own identity."""
    staging, spool, state = roots
    fault_point = promote_move.fault_point

    def swap(name):
        if name == "promote-after-receipt":
            (staging / "a.pdf").unlink()
            (staging / "a.pdf").write_bytes(b"replacement bytes")
        fault_point(name)

    with Promoter(*roots, quiet=0) as promoter:
        (staging / "a.pdf").write_bytes(source.read_bytes())
        monkeypatch.setattr(promote_move, "fault_point", swap)
        (receipt,) = promoter.round().quarantined
    assert receipt.reason == "unstable" and receipt.stayed_in_staging is False
    assert receipt.sha256 is None and receipt.page_count is None
    assert receipt.size_bytes == len(b"replacement bytes")
    assert (state / receipt.location).read_bytes() == b"replacement bytes"
    assert not list(staging.iterdir()) and not list(spool.iterdir())
