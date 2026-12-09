"""Startup recovery takes an entry for the inspected file only with its type and bytes (#9).

ext4 can give a new entry the inode number of a file that was just deleted, so a symlink or a
socket in an interrupted batch can carry the inspected `(dev, inode)`. Recovery checks a batch
against its `promoting` receipt before it states a location:
- In a batch with its manifest, such an entry differs from the inspected bytes: recovery stops
  for an operator and names the receipt. Hashing it instead raised `OSError` (ELOOP for a
  symlink, ENXIO for a socket): `escl-pull` failed with that errno, and the promoter refused to
  start with a layout error that named no receipt.
- In a hidden batch without a manifest, such an entry is quarantined as `unstable` without a
  hash, even when its inode number, size and mtime all match the receipt. So is a regular file
  with those values and other bytes: a new file on a reused number, or the original written
  in place and its mtime reset.
"""

import os
import socket

import pytest

from iceshelf_capture import promote_recovery
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.escl_pull import layout
from iceshelf_capture.models_promote import PromoteReceipt
from iceshelf_capture.promote import Promoter
from iceshelf_capture.promote_move import DIR_FLAGS, Handover, new_id
from iceshelf_capture.publication import canonical_json, sha256

pytest_plugins = ("tests.test_promote",)


def symlink(path, tmp_path):
    target = tmp_path / "target.pdf"
    target.write_bytes(b"untouched")
    path.symlink_to(target)


def other_bytes(path, _tmp_path):
    path.write_bytes(b"%PDF-1.7 other bytes\n")


def hard_linked(path, tmp_path):
    """The inspected bytes, with a second name that a writer could still use."""
    path.write_bytes(b"%PDF-1.7 inspected bytes\n")
    os.link(path, tmp_path / "link.pdf")


def unix_socket(path, _tmp_path):
    # A relative bind keeps the address under the 108-byte limit of sun_path.
    cwd = os.getcwd()
    os.chdir(path.parent)
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
            server.bind(path.name)
    finally:
        os.chdir(cwd)


def interrupted_batch(roots, tmp_path, directory, make, *, manifest=True, same_identity=False):
    """A batch whose entry is `make`'s entry on the receipt's forged (dev, inode).

    With `same_identity` the receipt also takes the entry's size and mtime, as a producer that
    controls a symlink's target length and sets its mtime could arrange.
    """
    _, spool, _ = roots
    identifier = new_id()
    batch = spool / (directory + identifier)
    batch.mkdir(mode=0o700)
    make(batch / "a.pdf", tmp_path)
    entry = os.stat(batch / "a.pdf", follow_symlinks=False)
    data = b"%PDF-1.7 inspected bytes\n"
    if same_identity:
        data = data[:9] + b"x" * (entry.st_size - 9)
    record = PromoteReceipt(
        id=identifier,
        staging_name="a.pdf",
        staging_name_hex=b"a.pdf".hex(),
        identity=(entry.st_dev, entry.st_ino, len(data), entry.st_mtime_ns, entry.st_ctime_ns),
        sha256=sha256(data),
        size_bytes=len(data),
        page_count=1,
        state="promoting",
    )
    if manifest:
        (batch / "intake.json").write_bytes(canonical_json(Handover.manifest(record)) + b"\n")
    with Promoter(*roots, quiet=0) as promoter:
        promoter.handover.receipt(record)
    return record, batch, entry


def assert_unresolved(error, record, roots, batch, entry, tmp_path):
    """No terminal receipt, nothing moved, and the stop names the receipt to resolve."""
    staging, _, state = roots
    assert str(error.value).endswith(f"Promotion receipt: {record.id}.promoting.json.")
    receipts = [path.name for path in (state / "receipts").iterdir()]
    assert receipts == [f"{record.id}.promoting.json"]
    assert sorted(path.name for path in batch.iterdir()) == ["a.pdf", "intake.json"]
    assert os.stat(batch / "a.pdf", follow_symlinks=False).st_mode == entry.st_mode
    assert not list((state / "quarantine").iterdir()) and not list(staging.iterdir())
    if (tmp_path / "target.pdf").exists():
        assert (tmp_path / "target.pdf").read_bytes() == b"untouched"


@pytest.mark.parametrize(
    ("directory", "make"),
    [("scan-", symlink), ("scan-", unix_socket), (".spcap-promote-", symlink)],
    ids=["published-symlink", "published-socket", "hidden-symlink"],
)
def test_the_promoter_stops_for_an_operator(roots, tmp_path, directory, make):
    record, batch, entry = interrupted_batch(roots, tmp_path, directory, make)
    with pytest.raises(CaptureError, match="differs from inspected bytes") as error:
        with Promoter(*roots, quiet=0):
            pass
    assert_unresolved(error, record, roots, batch, entry, tmp_path)


def test_the_handover_recovery_used_by_escl_pull_stops_for_an_operator(roots, tmp_path):
    """escl-pull calls Handover.recover without the promoter's start-up error handling."""
    staging, spool, state = roots
    record, batch, entry = interrupted_batch(roots, tmp_path, "scan-", symlink)
    paths = (staging, spool, state / "receipts", state / "quarantine")
    descriptors = [os.open(path, DIR_FLAGS) for path in paths]
    try:
        with pytest.raises(CaptureError, match="differs from inspected bytes") as error:
            Handover(*descriptors, after_move=None).recover()
    finally:
        for descriptor in descriptors:
            os.close(descriptor)
    assert_unresolved(error, record, roots, batch, entry, tmp_path)


def content(path):
    return os.readlink(path) if path.is_symlink() else path.read_bytes()


@pytest.mark.parametrize(
    ("make", "same_identity"),
    [(symlink, True), (symlink, False), (other_bytes, True), (hard_linked, False)],
    ids=["symlink-same-identity", "symlink-other-identity", "file-other-bytes", "hard-linked"],
)
def test_a_hidden_entry_without_a_manifest_is_unstable_without_a_hash(
    roots, tmp_path, make, same_identity
):
    """Before the fix, an entry with the receipt's identity was `interrupted` with its hash."""
    staging, spool, state = roots
    record, batch, entry = interrupted_batch(
        roots, tmp_path, ".spcap-promote-", make, manifest=False, same_identity=same_identity
    )
    before = content(batch / "a.pdf")
    with Promoter(*roots, quiet=0) as promoter:
        (receipt,) = promoter.recovered
    assert receipt.id == record.id and receipt.state == "quarantined"
    assert receipt.reason == "unstable" and receipt.stayed_in_staging is False
    assert receipt.sha256 is None and receipt.page_count is None
    assert tuple(receipt.identity[:4]) == (
        entry.st_dev,
        entry.st_ino,
        entry.st_size,
        entry.st_mtime_ns,
    )
    quarantined = state / "quarantine" / f"{record.id}-a.pdf"
    assert receipt.location == f"quarantine/{quarantined.name}"
    assert os.stat(quarantined, follow_symlinks=False).st_ino == entry.st_ino
    assert content(quarantined) == before
    assert not batch.exists() and not list(staging.iterdir()) and not list(spool.iterdir())
    if (tmp_path / "target.pdf").exists():
        assert (tmp_path / "target.pdf").read_bytes() == b"untouched"


def test_escl_pull_still_quarantines_its_leftover_download_as_interrupted(tmp_path):
    """A hand-over rollback leaves a non-regular entry in `STATE/downloads`.

    Without a receipt there are no inspected bytes to prove: the next start quarantines it as
    `interrupted`, as documented for the hand-over.
    """
    spool, state = tmp_path / "escl-spool", tmp_path / "escl-state"
    spool.mkdir()
    state.mkdir(mode=0o700)
    with layout(spool, state):
        pass
    symlink(state / "downloads" / "scan.pdf", tmp_path)
    with layout(spool, state) as (_, _, recovered):
        (receipt,) = recovered
    assert receipt.state == "quarantined" and receipt.reason == "interrupted"
    assert receipt.sha256 is None and receipt.location is not None
    assert (state / receipt.location).is_symlink()
    assert not list((state / "downloads").iterdir()) and not list(spool.iterdir())
    assert (tmp_path / "target.pdf").read_bytes() == b"untouched"


def test_an_entry_that_vanishes_during_recovery_stops_naming_the_receipt(
    roots, tmp_path, monkeypatch
):
    """The entry leaves the hidden directory after the listing: no raw ENOENT (#9)."""
    _, _, state = roots
    record, batch, _ = interrupted_batch(
        roots, tmp_path, ".spcap-promote-", other_bytes, manifest=False
    )

    def vanish(directory, name, receipt):
        os.unlink(name, dir_fd=directory)
        return False

    monkeypatch.setattr(promote_recovery, "matches_source", vanish)
    with pytest.raises(CaptureError, match="unresolved") as error:
        with Promoter(*roots, quiet=0):
            pass
    assert str(error.value).endswith(f"Promotion receipt: {record.id}.promoting.json.")
    receipts = [path.name for path in (state / "receipts").iterdir()]
    assert receipts == [f"{record.id}.promoting.json"] and batch.exists()
