"""Recovery must prove a location before publishing immutable terminal evidence."""

import json
import os

import pytest
import test_promote as helpers
from test_promote_publication_residue import crash, recover

from iceshelf_capture.errors import CaptureError
from iceshelf_capture.ingest import ingest_once
from iceshelf_capture.intake_store import list_intakes
from iceshelf_capture.promote import Promoter
from iceshelf_capture.publication import sha256
from tests.escl_sim import EsclSimulator, e1_one_sheet

roots = helpers.roots


def receipts(roots):
    return {p.name: p.read_bytes() for p in (roots[2] / "receipts").iterdir()}


@pytest.mark.parametrize("producer", ["promoter", "escl"])
def test_acknowledgement_before_recovery_keeps_truthful_receipt(
    roots, source, tls_material, producer
):
    scenario = e1_one_sheet()
    with EsclSimulator(scenario, tls_material) as sim:
        record = crash(roots, source, "after_publish", producer, sim)
        data = source.read_bytes() if producer == "promoter" else scenario.next_documents[0].data
        store = roots[2].parent / "store"
        intake = ingest_once(roots[1], store, min_age=0)
        (ack,) = intake.acknowledged
        assert len(intake.secured) == 1
        location = "acknowledged/" + ack.intake_id
        moved = roots[1] / location / record["staging_name"]
        assert (moved.stat().st_dev, moved.stat().st_ino) == tuple(record["identity"][:2])
        assert sha256(moved.read_bytes()) == record["sha256"] == sha256(data)
        scenario.initial_adf_state = "ScannerAdfEmpty"
        (result,) = recover(roots, producer, sim)
        assert result.state == "promoted"
        assert result.reason is None
        assert result.location == location
        assert result.stayed_in_staging is False
        terminal = roots[2] / "receipts" / (record["id"] + ".promoted.json")
        assert json.loads(terminal.read_bytes()) == result.model_dump(mode="json")
        before = receipts(roots)
        for _ in range(2):
            assert not recover(roots, producer, sim)
            assert receipts(roots) == before
            assert not ingest_once(roots[1], store, min_age=0).secured
        (secured,) = list_intakes(store)
        assert secured.intake_id == ack.intake_id
        assert (store / "originals" / record["sha256"]).read_bytes() == data
        assert moved.read_bytes() == data
    with Promoter(*roots, quiet=0) as promoter:
        (roots[0] / "later.pdf").write_bytes(source.read_bytes())
        (later,) = promoter.round().promoted
        assert later.sha256 == sha256(source.read_bytes())
    assert len(ingest_once(roots[1], store, min_age=0).secured) == 1
    assert not ingest_once(roots[1], store, min_age=0).secured
    assert len(list_intakes(store)) == 2


@pytest.mark.parametrize("replacement", [False, True])
def test_ambiguous_disappearance_leaves_receipt_unresolved(roots, source, replacement):
    record = crash(roots, source, "after_publish")
    batch = roots[1] / ("scan-" + record["id"])
    elsewhere = roots[2].parent / "unproven-location"
    batch.rename(elsewhere)
    if replacement:
        (roots[0] / record["staging_name"]).write_bytes(source.read_bytes())
    before = receipts(roots)
    for _ in range(2):
        with pytest.raises(CaptureError, match="unresolved") as caught:
            with Promoter(*roots, quiet=0):
                pass
        # The stop names the generated receipt an operator has to resolve.
        assert str(caught.value).endswith(f"Promotion receipt: {record['id']}.promoting.json.")
        assert receipts(roots) == before
        assert (elsewhere / record["staging_name"]).read_bytes() == source.read_bytes()
    assert not list((roots[2] / "quarantine").iterdir())


@pytest.mark.parametrize(
    "damage", ["replaced", "altered", "manifest", "symlink", "unreadable", "unknown"]
)
def test_acknowledged_location_requires_original_identity_and_manifest(roots, source, damage):
    if damage == "unreadable" and os.geteuid() == 0:
        pytest.skip("directory permissions do not bind root")
    record = crash(roots, source, "after_publish")
    store = roots[2].parent / "store"
    (ack,) = ingest_once(roots[1], store, min_age=0).acknowledged
    batch = roots[1] / "acknowledged" / ack.intake_id
    pdf = batch / record["staging_name"]
    if damage == "replaced":
        pdf.rename(roots[2].parent / "original.pdf")
        pdf.write_bytes(source.read_bytes())
    elif damage == "altered":
        pdf.write_bytes(b"altered PDF")
    elif damage == "manifest":
        (batch / "intake.json").write_bytes(b'{"schema_version":"intake/1","files":[]}\n')
    elif damage == "symlink":
        outside = roots[2].parent / "outside"
        batch.rename(outside)
        batch.symlink_to(outside, target_is_directory=True)
    elif damage == "unreadable":
        batch.chmod(0)
    else:
        (batch / "unknown").write_bytes(b"preserve me")
    before = receipts(roots)
    try:
        for _ in range(2):
            with pytest.raises(CaptureError, match="unresolved"):
                with Promoter(*roots, quiet=0):
                    pass
            assert receipts(roots) == before
    finally:
        if damage == "unreadable":
            batch.chmod(0o700)
    assert len(list_intakes(store)) == 1
    assert (store / "originals" / record["sha256"]).read_bytes() == source.read_bytes()
    if damage == "unknown":
        assert (batch / "unknown").read_bytes() == b"preserve me"


def test_genuine_interrupted_quarantine_receipt_remains_truthful(roots, source):
    record = crash(roots, source, "before_manifest_link")
    with Promoter(*roots, quiet=0) as promoter:
        (result,) = promoter.round().quarantined
    assert result.state == "quarantined"
    assert result.reason == "interrupted"
    assert result.location.startswith("quarantine/" + record["id"] + "-")
    assert result.stayed_in_staging is False
    moved = roots[2] / result.location
    assert (moved.stat().st_dev, moved.stat().st_ino) == tuple(record["identity"][:2])
    assert sha256(moved.read_bytes()) == result.sha256 == record["sha256"]
    before = receipts(roots)
    with Promoter(*roots, quiet=0) as promoter:
        assert not promoter.round().quarantined
    assert receipts(roots) == before


def test_still_staged_claim_requires_matching_original(roots, source):
    record = crash(roots, source, "after_publish")
    batch = roots[1] / ("scan-" + record["id"])
    (batch / record["staging_name"]).rename(roots[0] / record["staging_name"])
    (batch / "intake.json").unlink()
    batch.rmdir()
    with Promoter(*roots, quiet=0) as promoter:
        report = promoter.round()
    result = next(r for r in report.quarantined if r.id == record["id"])
    assert result.state == "quarantined"
    assert result.reason == "interrupted"
    assert result.location is None
    assert result.stayed_in_staging is True
    # Startup handling independently moves that proven staged occurrence to quarantine.
    assert len(report.quarantined) == 2
    assert not list(roots[0].iterdir())


@pytest.mark.parametrize("where", ["quarantine", "staging"])
def test_own_occurrence_changed_after_inspection_is_recorded_unstable(roots, source, where):
    """The receipt's own inode with changed bytes is a known location, not an unresolved one."""
    record = crash(roots, source, "before_manifest_link")
    hidden = roots[1] / (".spcap-promote-" + record["id"])
    name = record["staging_name"]
    moved = (
        roots[2] / "quarantine" / f"{record['id']}-{name}"
        if where == "quarantine"
        else roots[0] / name
    )
    (hidden / name).rename(moved)
    clear(hidden)
    with moved.open("ab") as stream:
        stream.write(b"\n% appended after inspection\n")
    with Promoter(*roots, quiet=0) as promoter:
        report = promoter.round()
    result = next(r for r in report.quarantined if r.id == record["id"])
    assert result.reason == "unstable"
    assert result.sha256 is None and result.page_count is None
    assert tuple(result.identity[:2]) == tuple(record["identity"][:2])
    if where == "quarantine":
        assert result.location == f"quarantine/{record['id']}-{name}"
        assert result.stayed_in_staging is False
        assert result.size_bytes == moved.stat().st_size
        assert moved.read_bytes().endswith(b"% appended after inspection\n")
    else:
        assert result.location is None and result.stayed_in_staging is True
    before = receipts(roots)
    with Promoter(*roots, quiet=0) as promoter:
        assert not [r for r in promoter.round().quarantined if r.id == record["id"]]
    assert {k: v for k, v in receipts(roots).items() if record["id"] in k} == {
        k: v for k, v in before.items() if record["id"] in k
    }


def test_replacement_inode_at_the_quarantine_name_stays_unresolved(roots, source):
    record = crash(roots, source, "before_manifest_link")
    hidden = roots[1] / (".spcap-promote-" + record["id"])
    name = record["staging_name"]
    (hidden / name).rename(roots[2].parent / "elsewhere.pdf")
    clear(hidden)
    (roots[2] / "quarantine" / f"{record['id']}-{name}").write_bytes(source.read_bytes() + b"x")
    with pytest.raises(CaptureError, match="unresolved"):
        with Promoter(*roots, quiet=0):
            pass


def clear(hidden):
    """Remove the crash's manifest temporary: the unstable path stops before the manifest."""
    for entry in hidden.iterdir():
        entry.unlink()
    hidden.rmdir()
