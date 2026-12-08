"""Startup recovery never hashes an entry that is not a regular file (#9).

ext4 gives a new entry the inode number of a file that was just deleted, so a symlink in a
batch can carry the inspected `(dev, inode)`. Recovery checks a batch against its `promoting`
receipt before it states a location. An entry that is not a regular file differs from the
inspected bytes: recovery stops for an operator and names the receipt, as for any other batch
that differs. Hashing the symlink instead raised `OSError(ELOOP)`: `escl-pull` failed with that
errno, and the promoter refused to start with a layout error that named no receipt.
"""

import os

import pytest

from iceshelf_capture.errors import CaptureError
from iceshelf_capture.models_promote import PromoteReceipt
from iceshelf_capture.promote import Promoter
from iceshelf_capture.promote_move import DIR_FLAGS, Handover, new_id
from iceshelf_capture.publication import canonical_json, sha256

pytest_plugins = ("tests.test_promote",)


def symlink_batch(roots, tmp_path, directory):
    """An interrupted batch whose entry is a symlink on the receipt's forged (dev, inode)."""
    _, spool, _ = roots
    data = b"%PDF-1.7 inspected bytes\n"
    identifier = new_id()
    batch = spool / (directory + identifier)
    batch.mkdir(mode=0o700)
    target = tmp_path / "target.pdf"
    target.write_bytes(b"untouched")
    (batch / "a.pdf").symlink_to(target)
    link = os.stat(batch / "a.pdf", follow_symlinks=False)
    record = PromoteReceipt(
        id=identifier,
        staging_name="a.pdf",
        staging_name_hex=b"a.pdf".hex(),
        identity=(link.st_dev, link.st_ino, len(data), link.st_mtime_ns, link.st_ctime_ns),
        sha256=sha256(data),
        size_bytes=len(data),
        page_count=1,
        state="promoting",
    )
    (batch / "intake.json").write_bytes(canonical_json(Handover.manifest(record)) + b"\n")
    with Promoter(*roots, quiet=0) as promoter:
        promoter.handover.receipt(record)
    return identifier, batch, target


def assert_unresolved(error, identifier, roots, batch, target):
    """No terminal receipt, nothing moved, and the stop names the receipt to resolve."""
    _, _, state = roots
    assert str(error.value).endswith(f"Promotion receipt: {identifier}.promoting.json.")
    receipts = [path.name for path in (state / "receipts").iterdir()]
    assert receipts == [f"{identifier}.promoting.json"]
    assert sorted(path.name for path in batch.iterdir()) == ["a.pdf", "intake.json"]
    assert (batch / "a.pdf").is_symlink()
    assert target.read_bytes() == b"untouched"
    assert not list((state / "quarantine").iterdir())


@pytest.mark.parametrize("directory", ["scan-", ".spcap-promote-"], ids=["published", "hidden"])
def test_the_promoter_stops_for_an_operator(roots, tmp_path, directory):
    identifier, batch, target = symlink_batch(roots, tmp_path, directory)
    with pytest.raises(CaptureError, match="differs from inspected bytes") as error:
        with Promoter(*roots, quiet=0):
            pass
    assert_unresolved(error, identifier, roots, batch, target)


def test_the_handover_recovery_used_by_escl_pull_stops_for_an_operator(roots, tmp_path):
    """escl-pull calls Handover.recover without the promoter's start-up error handling."""
    staging, spool, state = roots
    identifier, batch, target = symlink_batch(roots, tmp_path, "scan-")
    paths = (staging, spool, state / "receipts", state / "quarantine")
    descriptors = [os.open(path, DIR_FLAGS) for path in paths]
    try:
        with pytest.raises(CaptureError, match="differs from inspected bytes") as error:
            Handover(*descriptors, after_move=None).recover()
    finally:
        for descriptor in descriptors:
            os.close(descriptor)
    assert_unresolved(error, identifier, roots, batch, target)
