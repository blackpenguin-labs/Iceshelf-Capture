"""Startup recovery stops that name what an operator has to resolve, and one-lookup proofs.

- An unrecorded quarantine entry that is a symlink stopped the promoter with a layout error and
  `escl-pull` with a raw `OSError(ELOOP)`; both now name the quarantine entry.
- A symlinked `intake.json` or batch directory stopped with a layout error that named no
  receipt; the stop now ends with the receipt name, and no terminal receipt is written.
- `_complete` compared the batch file's identity on one lookup and hashed it on a second: a
  replacement with the same bytes in between was recorded as `promoted`.
"""

import os

import pytest

from iceshelf_capture import promote_recovery
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.escl_pull import layout
from iceshelf_capture.models_promote import PromoteReceipt
from iceshelf_capture.promote import Promoter
from iceshelf_capture.promote_move import Handover, new_id
from iceshelf_capture.publication import canonical_json, sha256

pytest_plugins = ("tests.test_promote",)

DATA = b"%PDF-1.7 inspected bytes\n"
UNRECORDED = "pr-20261208T000000Z-0123456789abcdef-a.pdf"


def start(roots):
    with Promoter(*roots, quiet=0) as promoter:
        return promoter.recovered


def snapshot(roots):
    return {root: sorted(path.name for path in root.rglob("*")) for root in roots}


def batch(roots, tmp_path, *, directory="scan-", link_manifest=False, link_dir=False):
    """A batch with its manifest and `promoting` receipt, as recovery finds it after a crash."""
    _, spool, _ = roots
    identifier = new_id()
    real = tmp_path / ("real-" + identifier) if link_dir else spool / (directory + identifier)
    real.mkdir(mode=0o700)
    (real / "a.pdf").write_bytes(DATA)
    info = os.stat(real / "a.pdf")
    record = PromoteReceipt(
        id=identifier,
        staging_name="a.pdf",
        staging_name_hex=b"a.pdf".hex(),
        identity=(info.st_dev, info.st_ino, len(DATA), info.st_mtime_ns, info.st_ctime_ns),
        sha256=sha256(DATA),
        size_bytes=len(DATA),
        page_count=1,
        state="promoting",
    )
    manifest = canonical_json(Handover.manifest(record)) + b"\n"
    if link_manifest:
        (tmp_path / "manifest.json").write_bytes(manifest)
        (real / "intake.json").symlink_to(tmp_path / "manifest.json")
    else:
        (real / "intake.json").write_bytes(manifest)
    if link_dir:
        (spool / (directory + identifier)).symlink_to(real)
    with Promoter(*roots, quiet=0) as promoter:
        promoter.handover.receipt(record)
    return record


def assert_retained(error, record, roots, before):
    """The stop names the receipt; nothing is written, moved, or quarantined."""
    _, _, state = roots
    assert str(error.value).endswith(f"Promotion receipt: {record.id}.promoting.json.")
    receipts = [path.name for path in (state / "receipts").iterdir()]
    assert receipts == [f"{record.id}.promoting.json"]
    assert snapshot(roots) == before


def test_a_symlinked_unrecorded_quarantine_entry_is_named_by_the_promoter(roots, tmp_path):
    _, _, state = roots
    start(roots)
    (tmp_path / "target.pdf").write_bytes(b"untouched")
    (state / "quarantine" / UNRECORDED).symlink_to(tmp_path / "target.pdf")
    before = snapshot(roots)
    with pytest.raises(CaptureError, match="must be a regular file") as error:
        start(roots)
    assert str(error.value).endswith(f"Quarantine entry: quarantine/{UNRECORDED}.")
    assert not list((state / "receipts").iterdir()) and snapshot(roots) == before
    assert (tmp_path / "target.pdf").read_bytes() == b"untouched"


def test_a_symlinked_unrecorded_quarantine_entry_is_named_by_escl_pull(tmp_path):
    """escl-pull calls Handover.recover without the promoter's mapping of OSError."""
    spool, state = tmp_path / "escl-spool", tmp_path / "escl-state"
    spool.mkdir()
    state.mkdir(mode=0o700)
    with layout(spool, state):
        pass
    (tmp_path / "target.pdf").write_bytes(b"untouched")
    (state / "quarantine" / UNRECORDED).symlink_to(tmp_path / "target.pdf")
    with pytest.raises(CaptureError, match="must be a regular file") as error:
        with layout(spool, state):
            pass
    assert str(error.value).endswith(f"Quarantine entry: quarantine/{UNRECORDED}.")
    assert not list((state / "receipts").iterdir())
    assert (state / "quarantine" / UNRECORDED).is_symlink()


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"link_manifest": True}, "metadata must be regular files"),
        ({"link_dir": True}, "batch must be a directory"),
        ({"link_dir": True, "directory": ".spcap-promote-"}, "batch must be a directory"),
    ],
    ids=["intake-json", "published-directory", "hidden-directory"],
)
def test_a_symlinked_batch_or_manifest_stops_naming_the_receipt(roots, tmp_path, kwargs, match):
    record = batch(roots, tmp_path, **kwargs)
    before = snapshot(roots)
    with pytest.raises(CaptureError, match=match) as error:
        start(roots)
    assert_retained(error, record, roots, before)


def test_a_same_bytes_replacement_during_the_hash_is_not_promoted(roots, tmp_path, monkeypatch):
    """A concurrent writer replaces the batch file after its identity check, before the hash."""
    _, spool, _ = roots
    record = batch(roots, tmp_path)
    entry = spool / f"scan-{record.id}" / "a.pdf"
    before = snapshot(roots)
    real_hash = promote_recovery.hash_descriptor
    swapped = []

    def swap(descriptor, *, limit):
        if not swapped:
            entry.unlink()
            entry.write_bytes(DATA)  # the inspected bytes on a new inode
            swapped.append(entry.stat().st_ino)
        return real_hash(descriptor, limit=limit)

    monkeypatch.setattr(promote_recovery, "hash_descriptor", swap)
    with pytest.raises(CaptureError, match="differs from inspected bytes") as error:
        start(roots)
    assert swapped == [entry.stat().st_ino] and swapped[0] != record.identity[1]
    assert_retained(error, record, roots, before)


def test_a_symlink_swapped_in_before_the_open_stops_naming_the_receipt(
    roots, tmp_path, monkeypatch
):
    """A symlink at the batch file's name gives the receipt's stop, not a layout error."""
    _, spool, _ = roots
    record = batch(roots, tmp_path)
    entry = spool / f"scan-{record.id}" / "a.pdf"
    (tmp_path / "target.pdf").write_bytes(b"untouched")
    before = snapshot(roots)
    real_open = promote_recovery.open_entry

    def swap(directory, name, flags, message):
        if not entry.is_symlink():
            entry.unlink()
            entry.symlink_to(tmp_path / "target.pdf")
        return real_open(directory, name, flags, message)

    monkeypatch.setattr(promote_recovery, "open_entry", swap)
    with pytest.raises(CaptureError, match="differs from inspected bytes") as error:
        start(roots)
    assert entry.is_symlink()
    assert_retained(error, record, roots, before)
    assert (tmp_path / "target.pdf").read_bytes() == b"untouched"
