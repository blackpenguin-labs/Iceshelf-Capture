"""Crash recovery and late races for rename-only scanner handover."""

import json
import os
import select
import signal
import subprocess
import sys

import pytest
import test_promote as helpers

from iceshelf_capture import inotify_linux as ino
from iceshelf_capture import promote_move, worker_runner
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.intake_snapshot import identity_of
from iceshelf_capture.models_promote import PromoteReceipt
from iceshelf_capture.promote import Promoter
from iceshelf_capture.publication import canonical_json, sha256

roots = helpers.roots
clock = helpers.clock
settle = helpers.settle
ID = helpers.ID


def prepared(roots, source, name="scan.pdf"):
    staging, _, state = roots
    path = staging / name
    path.write_bytes(source.read_bytes())
    with Promoter(*roots) as promoter:
        record = PromoteReceipt(
            id=ID,
            staging_name=name,
            staging_name_hex=os.fsencode(name).hex(),
            identity=identity_of(path.stat()),
            sha256=sha256(source.read_bytes()),
            size_bytes=path.stat().st_size,
            page_count=3,
            state="promoting",
        )
        promoter.handover.receipt(record)
    return record, state / "receipts"


@pytest.mark.parametrize(
    "phase", ["nothing", "empty", "file", "manifest", "published", "quarantined"]
)
def test_each_interrupted_state_recovers_once(roots, source, phase):
    staging, spool, state = roots
    record, receipts = prepared(roots, source)
    hidden, final = spool / (".spcap-promote-" + ID), spool / ("scan-" + ID)
    if phase in {"empty", "file", "manifest", "published"}:
        hidden.mkdir()
    if phase in {"file", "manifest", "published"}:
        os.rename(staging / "scan.pdf", hidden / "scan.pdf")
    if phase in {"manifest", "published"}:
        (hidden / "intake.json").write_bytes(
            canonical_json(promote_move.Handover.manifest(record)) + b"\n"
        )
    if phase == "published":
        os.rename(hidden, final)
    if phase == "quarantined":
        os.rename(staging / "scan.pdf", state / "quarantine" / (ID + "-scan.pdf"))
    with Promoter(*roots, quiet=0) as promoter:
        report = promoter.round()
    if phase in {"manifest", "published"}:
        assert [r.id for r in report.promoted] == [ID]
        assert final.is_dir() and not hidden.exists()
        assert (receipts / (ID + ".promoted.json")).exists()
    else:
        receipt = json.loads((receipts / (ID + ".quarantined.json")).read_bytes())
        assert receipt["reason"] == "interrupted"
        assert receipt["stayed_in_staging"] == (phase in {"nothing", "empty"})
        assert not hidden.exists()
        assert all(r.reason in {"interrupted", "unobserved_close"} for r in report.quarantined)
    before = {p.name: p.read_bytes() for p in receipts.iterdir()}
    with Promoter(*roots) as promoter:
        assert not promoter.round().promoted
    assert {p.name: p.read_bytes() for p in receipts.iterdir()} == before
    locations = [p for p in state.joinpath("quarantine").iterdir()] + list(final.glob("scan.pdf"))
    assert len(locations) == 1 and locations[0].read_bytes() == source.read_bytes()


@pytest.mark.parametrize(
    "fault",
    [
        "promote-after-receipt",
        "promote-after-move",
        "promote-after-manifest",
        "promote-after-publish",
    ],
)
def test_sigkill_recovers_without_loss_or_duplicate(roots, source, fault):
    from pathlib import Path

    staging, spool, state = roots
    launcher = Path(__file__).with_name("resume_launcher.py")
    env = dict(os.environ, ICESHELF_CAPTURE_FAULT_POINT=fault)
    # The launcher enables only test fault points; tests explicitly choose weaker isolation.
    # Emit idle reports for readiness; the CLI intentionally suppresses those reports.
    code = (
        "from iceshelf_capture import limits, resume; "
        "limits.DEFAULT_MODE='limits-only'; resume._ALLOW_FAULT_POINTS=True; "
        "from pathlib import Path; from iceshelf_capture.promote import promote; "
        "import sys; promote(*map(Path, sys.argv[1:]), quiet=0.05, "
        "on_report=lambda r: print(r.model_dump_json(), flush=True))"
    )
    assert launcher.exists()
    process = subprocess.Popen(
        [
            sys.executable,
            "-c",
            code,
            str(staging),
            str(spool),
            str(state),
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        # The first report proves startup reconciliation and the event reader are ready.
        assert select.select([process.stdout], [], [], 15)[0], "No startup report"
        assert json.loads(process.stdout.readline())["promoted"] == []
        (staging / "scan.pdf").write_bytes(source.read_bytes())
        stdout, stderr = process.communicate(timeout=15)
        assert process.returncode == -signal.SIGKILL, (stdout, stderr)
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()
    with Promoter(*roots) as promoter:
        promoter.round()
    paths = list((state / "quarantine").iterdir()) + list(spool.glob("scan-*/scan.pdf"))
    assert len(paths) == 1 and paths[0].read_bytes() == source.read_bytes()
    assert not list(staging.iterdir())
    assert not list(spool.glob(".spcap-promote-*"))


def test_overflow_quarantines_even_if_a_later_close_is_queued(roots, source, monkeypatch):
    staging, spool, _ = roots
    with Promoter(*roots, quiet=0) as promoter:
        (staging / "scan.pdf").write_bytes(source.read_bytes())
        real = promoter.reader.events_with_cookies
        queued = [
            (ino.IN_CREATE, "scan.pdf", 0),
            (ino.IN_Q_OVERFLOW, "", 0),
            (ino.IN_CLOSE_WRITE, "scan.pdf", 0),
        ]
        monkeypatch.setattr(promoter.reader, "events_with_cookies", lambda: queued)
        promoter.events()
        monkeypatch.setattr(promoter.reader, "events_with_cookies", real)
        assert promoter.round().quarantined[0].reason == "unobserved_close"
    assert not list(spool.iterdir())


def test_late_inode_swap_is_restored_and_quarantined(roots, source, monkeypatch):
    staging, spool, _ = roots
    real = promote_move.rename
    replacement = source.read_bytes() + b"replacement"
    with Promoter(*roots, quiet=0) as promoter:
        path = staging / "scan.pdf"
        path.write_bytes(source.read_bytes())

        def swap(src, dst, source_fd, target_fd):
            if source_fd == promoter.staging and dst == "scan.pdf":
                other = staging.parent / "other"
                other.write_bytes(replacement)
                os.rename(other, path)
            real(src, dst, source_fd, target_fd)

        monkeypatch.setattr(promote_move, "rename", swap)
        receipt = promoter.round().quarantined[0]
        assert receipt.reason == "unstable"
        assert (roots[2] / receipt.location).read_bytes() == replacement
        # The receipt must describe the quarantined bytes, not the inspected original.
        assert receipt.size_bytes == len(replacement)
        assert receipt.sha256 is None and receipt.page_count is None
        assert not promoter.departed
        # Consume the final own MOVED_FROM in the next round as well.
        report = promoter.round()
        assert report.withdrawn == 0
        assert not promoter.completion.files
    assert not list(spool.iterdir())


@pytest.mark.parametrize("original", ["scan.pdf", os.fsdecode(b"bad-\xff.pdf")])
def test_quarantine_move_without_receipt_recovers_actual_bytes(
    roots, source, monkeypatch, original
):
    staging, _, state = roots
    data = source.read_bytes()

    class Interrupted(Exception):
        pass

    def crash(point):
        if point == "promote-after-quarantine-move":
            raise Interrupted

    with Promoter(*roots) as promoter:
        (staging / original).write_bytes(data)
        monkeypatch.setattr(promote_move, "fault_point", crash)
        with pytest.raises(Interrupted):
            promoter.handover.quarantine_file(
                original, identity_of((staging / original).stat()), "unobserved_close"
            )
    (entry,) = (state / "quarantine").iterdir()
    before = identity_of(entry.stat())
    assert not list((state / "receipts").iterdir())
    assert not (staging / original).exists()
    # Recovery must describe the quarantined bytes themselves, not a stale inspection.
    entry.write_bytes(data + b"changed while offline")
    expected = identity_of(entry.stat())
    with Promoter(*roots) as promoter:
        (receipt,) = promoter.round().quarantined
    assert receipt.reason == "unrecorded"
    assert receipt.identity == expected and receipt.identity != before
    assert receipt.sha256 == sha256(data + b"changed while offline")
    assert receipt.size_bytes == expected[2]
    assert receipt.staging_name_hex == os.fsencode(original).hex()
    assert receipt.location == "quarantine/" + promote_move.display_name(entry.name)
    assert identity_of(entry.stat()) == expected
    published = state / "receipts" / (receipt.id + ".quarantined.json")
    content = published.read_bytes()
    with Promoter(*roots) as promoter:
        assert not promoter.round().quarantined
    assert published.read_bytes() == content
    assert identity_of(entry.stat()) == expected


def test_unrecorded_quarantine_read_is_size_bounded(roots, monkeypatch):
    _, _, state = roots
    with Promoter(*roots):
        pass
    entry = state / "quarantine" / (ID + "-scan.pdf")
    entry.write_bytes(b"initial")
    real = os.read
    requests = []

    def grow_during_read(fd, size):
        if os.fstat(fd).st_ino == entry.stat().st_ino:
            requests.append(size)
            if len(requests) == 1:
                with entry.open("ab") as stream:
                    stream.write(b"growing")
        return real(fd, size)

    monkeypatch.setattr(os, "read", grow_during_read)
    with pytest.raises(CaptureError, match="changed during recovery"):
        with Promoter(*roots):
            pass
    assert requests == [len(b"initial") + 1]
    assert entry.read_bytes() == b"initialgrowing"
    assert not list((state / "receipts").iterdir())


def test_own_rollback_arrival_is_not_a_completion_candidate(roots, source):
    staging, spool, _ = roots
    with Promoter(*roots, quiet=0) as promoter:
        path = staging / "scan.pdf"
        path.write_bytes(source.read_bytes())
        promoter.events()
        promoter.handover._rename("scan.pdf", "scan.pdf", promoter.staging, promoter.spool)
        promoter.events()
        promoter.handover._rename("scan.pdf", "scan.pdf", promoter.spool, promoter.staging)
        promoter.events()
        assert not promoter.completion.files
        assert promoter.completion.withdrawn == 0
        assert path.exists() and not (spool / "scan.pdf").exists()
        # An internal rollback is not an operator's atomic retry.
        assert promoter.round().quarantined[0].reason == "unobserved_close"
        assert promoter.round().withdrawn == 0


@pytest.mark.parametrize("withdraw", [False, True])
def test_same_name_producer_inode_is_not_suppressed(roots, source, withdraw):
    staging, spool, _ = roots
    with Promoter(*roots, quiet=0) as promoter:
        path = staging / "scan.pdf"
        path.write_bytes(source.read_bytes())
        promoter.events()
        promoter.handover._rename("scan.pdf", "scan.pdf", promoter.staging, promoter.spool)
        # Reuse the name before consuming the promoter's own queued MOVED_FROM.
        replacement = staging.parent / "replacement.pdf"
        replacement.write_bytes(source.read_bytes())
        os.rename(replacement, path)
        if withdraw:
            os.rename(path, replacement)
            newest = staging.parent / "newest.pdf"
            newest.write_bytes(source.read_bytes())
            os.rename(newest, path)
        promoter.events()
        candidate = promoter.completion.files["scan.pdf"]
        assert promoter.completion.withdrawn == int(withdraw)
        assert candidate.state == "closed"
        assert candidate.identity == identity_of(path.stat())
        assert candidate.identity[:2] != identity_of((spool / "scan.pdf").stat())[:2]
        assert promoter.round().promoted


@pytest.mark.parametrize("quarantined", [False, True])
@pytest.mark.parametrize("name", ["x" * 251 + ".pdf", "é" * 125 + ".pdf"])
def test_long_name_interrupted_promotion_recovers(roots, source, monkeypatch, quarantined, name):
    staging, _, state = roots
    record, _ = prepared(roots, source, name)
    expected = os.fsdecode(os.fsencode(record.id + "-" + name)[:255])

    class Interrupted(Exception):
        pass

    def crash(point):
        if point == "promote-after-quarantine-move":
            raise Interrupted

    if quarantined:
        with Promoter(*roots, recover=False) as promoter:
            monkeypatch.setattr(promote_move, "fault_point", crash)
            with pytest.raises(Interrupted):
                promoter.handover.quarantine_file(
                    name, record.identity, "interrupted", record=record
                )
        monkeypatch.undo()
    with Promoter(*roots) as promoter:
        (recovered,) = promoter.recovered
        assert recovered.id == record.id and recovered.reason == "interrupted"
        assert recovered.stayed_in_staging is not quarantined
        assert recovered.staging_name == name
        if quarantined:
            assert recovered.location == "quarantine/" + promote_move.display_name(expected)
            assert (state / "quarantine" / expected).read_bytes() == source.read_bytes()
        else:
            assert recovered.location is None and (staging / name).exists()
    with Promoter(*roots) as promoter:
        assert not promoter.recovered


def test_restore_does_not_reuse_another_names_departed_candidate(roots, source):
    staging, _, state = roots
    with Promoter(*roots, quiet=0) as promoter:
        path = staging / "earlier.pdf"
        path.write_bytes(source.read_bytes())
        promoter.events()
        promoter.handover._rename(
            path.name, "private.pdf", promoter.staging, promoter.handover.quarantine
        )
        promoter.events()
        # The same inode now needs restoring under a different source name. Its
        # earlier close must not serve as completion evidence for that name.
        moved = identity_of((state / "quarantine" / "private.pdf").stat())
        assert promoter._restore("other.pdf", "private.pdf", moved)
        assert "other.pdf" not in promoter.completion.files
        assert "earlier.pdf" in promoter.departed
        (receipt,) = promoter.round().quarantined
        assert receipt.reason == "unobserved_close"
        assert not list(roots[1].iterdir())


def test_changed_manifest_on_recovery_is_fail_closed(roots, source):
    staging, spool, _ = roots
    _, _ = prepared(roots, source)
    hidden = spool / (".spcap-promote-" + ID)
    hidden.mkdir()
    os.rename(staging / "scan.pdf", hidden / "scan.pdf")
    (hidden / "intake.json").write_bytes(b"{}")
    with pytest.raises(CaptureError, match="manifest"):
        with Promoter(*roots):
            pass
    assert (hidden / "scan.pdf").exists()


def test_change_during_inspection_waits_for_new_quiet_period(roots, source, monkeypatch, clock):
    path = roots[0] / "scan.pdf"
    real = worker_runner.inventory_snapshot_result

    def inspect_then_touch(*args, **kwargs):
        result = real(*args, **kwargs)
        os.utime(path, None)
        return result

    with Promoter(*roots, quiet=0.2) as promoter:
        path.write_bytes(source.read_bytes())
        monkeypatch.setattr(worker_runner, "inventory_snapshot_result", inspect_then_touch)
        assert settle(promoter, clock).waiting == ("scan.pdf",)
        assert path.exists() and not list(roots[1].iterdir())
