"""Real SIGKILL inside manifest publication, through both Handover producers."""

import json
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest
import test_promote as helpers

from iceshelf_capture.errors import CaptureError
from iceshelf_capture.escl_pull import escl_pull
from iceshelf_capture.ingest import ingest_once
from iceshelf_capture.intake_store import list_intakes
from iceshelf_capture.promote import Promoter
from iceshelf_capture.publication import sha256
from tests.escl_sim import EsclSimulator, e1_one_sheet

roots = helpers.roots
CHILD = r"""
import os, signal, sys
from pathlib import Path
from iceshelf_capture import promote_move
from iceshelf_capture.escl_pull import escl_pull
from iceshelf_capture.promote import Promoter
roots = tuple(Path(p) for p in sys.argv[1:4])
point, producer, source, url, pin = sys.argv[4:9]
mode = os.environ.get("ICESHELF_CAPTURE_TEST_ISOLATION", "limits-only")
real = os.link

def link(src, dst, *args, **kwargs):
    if dst == "intake.json" and point == "before_manifest_link":
        os.kill(os.getpid(), signal.SIGKILL)
    result = real(src, dst, *args, **kwargs)
    if dst == "intake.json" and point == "after_manifest_link":
        os.kill(os.getpid(), signal.SIGKILL)
    return result

os.link = link

def fault(name):
    if name == "promote-after-publish" and point == "after_publish":
        os.kill(os.getpid(), signal.SIGKILL)

promote_move.fault_point = fault
if producer == "promoter":
    with Promoter(*roots, quiet=0, mode=mode) as p:
        (roots[0] / "scan.pdf").write_bytes(Path(source).read_bytes())
        p.round()
else:
    escl_pull(url, roots[1], roots[2], pin=pin, mode=mode, poll_interval=0.005)
"""


def crash(roots, source, point, producer="promoter", sim=None):
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            CHILD,
            *map(str, roots),
            point,
            producer,
            str(source),
            sim.url if sim else "",
            sim.tls.fingerprint_sha256 if sim else "",
        ],
        cwd=Path(__file__).parents[1],
        capture_output=True,
        timeout=30,
    )
    assert result.returncode == -signal.SIGKILL, (result.stdout, result.stderr)
    (receipt,) = (roots[2] / "receipts").glob("*.promoting.json")
    return json.loads(receipt.read_bytes())


def pull(sim, roots):
    return escl_pull(
        sim.url, roots[1], roots[2], pin=sim.tls.fingerprint_sha256, poll_interval=0.005
    )


def recover(roots, producer, sim):
    if producer == "promoter":
        with Promoter(*roots, quiet=0) as promoter:
            report = promoter.round()
            return (*report.promoted, *report.quarantined)
    report = pull(sim, roots)
    assert report.outcome == "refused"
    return report.recovered


@pytest.mark.parametrize("producer", ["promoter", "escl"])
@pytest.mark.parametrize("point", ["before_manifest_link", "after_manifest_link", "after_publish"])
def test_sigkill_manifest_publication_converges(roots, source, tls_material, producer, point):
    scenario = e1_one_sheet()
    with EsclSimulator(scenario, tls_material) as sim:
        record = crash(roots, source, point, producer, sim)
        data = source.read_bytes() if producer == "promoter" else scenario.next_documents[0].data
        assert record["sha256"] == sha256(data)
        batch = roots[1] / (
            ("scan-" if point == "after_publish" else ".spcap-promote-") + record["id"]
        )
        pdf = batch / record["staging_name"]
        inode = (pdf.stat().st_dev, pdf.stat().st_ino)
        assert inode == tuple(record["identity"][:2])
        assert pdf.read_bytes() == data
        manifest_inode = None
        if point != "before_manifest_link":
            manifest_inode = (batch / "intake.json").stat().st_ino
        if point != "after_publish":
            (temporary,) = batch.glob(".spdf-*")
            assert temporary.read_bytes().startswith(b'{"files":')
            if point == "after_manifest_link":
                assert temporary.stat().st_ino == (batch / "intake.json").stat().st_ino
        scenario.initial_adf_state = "ScannerAdfEmpty"
        (recovered,) = recover(roots, producer, sim)
        before_link = point == "before_manifest_link"
        assert recovered.state == ("quarantined" if before_link else "promoted")
        if before_link:
            assert recovered.reason == "interrupted"
            secured_pdf = roots[2] / recovered.location
        else:
            secured_pdf = roots[1] / recovered.location / recovered.staging_name
        assert (secured_pdf.stat().st_dev, secured_pdf.stat().st_ino) == inode
        assert sha256(secured_pdf.read_bytes()) == record["sha256"]
        if not before_link:
            manifest = secured_pdf.parent / "intake.json"
            assert manifest.stat().st_ino == manifest_inode
            assert manifest.stat().st_nlink == 1
            assert json.loads(manifest.read_bytes())["files"][0]["sha256"] == record["sha256"]
        assert len(list(roots[1].glob("scan-*"))) == (0 if before_link else 1)
        assert not list(roots[1].glob(".spcap-promote-*"))
        if producer == "escl":
            assert not list((roots[2] / "downloads").iterdir())
        for _ in range(2):
            assert not recover(roots, producer, sim)
    store = roots[2].parent / "intake"
    intake = ingest_once(roots[1], store, min_age=0)
    assert len(intake.secured) == (0 if before_link else 1)
    assert not ingest_once(roots[1], store, min_age=0).secured
    if producer == "promoter":
        with Promoter(*roots, quiet=0) as promoter:
            (roots[0] / "later.pdf").write_bytes(source.read_bytes())
            (later,) = promoter.round().promoted
    else:
        later_scenario = e1_one_sheet()
        with EsclSimulator(later_scenario, tls_material) as sim:
            later = pull(sim, roots).receipt
            assert later.state == "promoted"
        data = later_scenario.next_documents[0].data
    assert later.sha256 == sha256(source.read_bytes() if producer == "promoter" else data)
    assert len(ingest_once(roots[1], store, min_age=0).secured) == 1
    assert not ingest_once(roots[1], store, min_age=0).secured
    assert len(list_intakes(store)) == (1 if before_link else 2)


def snapshot(batch):
    return {
        p.name: (p.lstat().st_ino, os.readlink(p) if p.is_symlink() else p.read_bytes())
        for p in batch.iterdir()
    }


@pytest.mark.parametrize("point", ["before_manifest_link", "after_manifest_link"])
@pytest.mark.parametrize(
    "damage",
    [
        "unknown",
        "symlink",
        "altered",
        "alias",
        "source_changed",
        "source_replaced",
        "source_alias",
        "mode",
        "multiple_temporaries",
        "manifest_symlink",
    ],
)
def test_unproven_residue_is_preserved_and_rejected(roots, source, point, damage):
    record = crash(roots, source, point)
    batch = roots[1] / (".spcap-promote-" + record["id"])
    (temporary,) = batch.glob(".spdf-*")
    if damage == "unknown":
        (batch / "unexpected").write_bytes(b"preserve unknown entry")
    elif damage == "symlink":
        temporary.unlink()
        temporary.symlink_to(source)
    elif damage == "altered":
        temporary.write_bytes(b'{"files": []}\n')
    elif damage == "alias":
        os.link(temporary, roots[2].parent / "external-alias")
    elif damage == "source_changed":
        (batch / record["staging_name"]).write_bytes(b"altered source")
    elif damage == "source_replaced":
        pdf = batch / record["staging_name"]
        pdf.rename(roots[2].parent / "original.pdf")
        pdf.write_bytes(source.read_bytes())
    elif damage == "source_alias":
        os.link(batch / record["staging_name"], roots[2].parent / "source-alias")
    elif damage == "mode":
        temporary.chmod(0o644)
    elif damage == "multiple_temporaries":
        (batch / (".spdf-" + "a" * 32)).write_bytes(temporary.read_bytes())
    else:
        manifest = batch / "intake.json"
        manifest.unlink(missing_ok=True)
        manifest.symlink_to(temporary.name)
    before = snapshot(batch)
    for _ in range(2):
        with pytest.raises(CaptureError) as caught:
            with Promoter(*roots, quiet=0):
                pass
        assert "layout" not in str(caught.value)  # A residue diagnosis, not a masked OSError.
        assert record["id"] + ".promoting.json" in str(caught.value)
        assert snapshot(batch) == before
    assert not list(roots[1].glob("scan-*"))
