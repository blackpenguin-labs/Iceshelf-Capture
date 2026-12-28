"""Held directory offsets must not hide completed downloads or recovery entries."""

import os

import pytest

from iceshelf_capture import escl_pull as pull_module
from iceshelf_capture import promote_move
from iceshelf_capture.escl_pull import escl_pull
from tests.escl_sim import EsclSimulator, e1_one_sheet


@pytest.mark.parametrize("duplex", [False, True])
def test_stale_download_listing_promotes_once(tmp_path, tls_material, monkeypatch, duplex):
    spool, state = tmp_path / "spool", tmp_path / "state"
    spool.mkdir()
    state.mkdir(mode=0o700)
    downloads = state / "downloads"
    listdir, lseek = os.listdir, os.lseek
    consumed = set()
    listings, rewinds = [], []

    def is_downloads(fd):
        return isinstance(fd, int) and os.readlink(f"/proc/self/fd/{fd}") == str(downloads)

    def stale_listdir(fd):
        names = listdir(fd)
        if is_downloads(fd):
            listings.append(tuple(names))
            if fd in consumed and names:
                consumed.remove(fd)
                return []  # A consumed stream misses the first post-create enumeration.
            consumed.add(fd)
        return names

    def rewind(fd, offset, whence):
        if is_downloads(fd) and offset == 0 and whence == os.SEEK_SET:
            rewinds.append(fd)
            consumed.discard(fd)
        return lseek(fd, offset, whence)

    monkeypatch.setattr(os, "listdir", stale_listdir)
    monkeypatch.setattr(os, "lseek", rewind)
    scenario = e1_one_sheet()
    with EsclSimulator(scenario, tls_material) as sim:

        def run():
            return escl_pull(
                sim.url,
                spool,
                state,
                pin=tls_material.fingerprint_sha256,
                duplex=duplex,
                mode="limits-only",
                poll_interval=0.005,
            )

        report = run()
        assert report.outcome == "promoted", report
        assert report.job_state == "Completed"
        assert report.document_count == 1
        (batch,) = spool.iterdir()
        assert (batch / report.receipt.staging_name).read_bytes() == scenario.next_documents[0].data
        assert not list(downloads.iterdir())
        scenario.initial_adf_state = "ScannerAdfEmpty"
        again = run()
        assert again.outcome == "refused"
        assert not again.recovered
        assert not again.quarantine_receipts
        assert list(spool.iterdir()) == [batch]
        assert not list(downloads.iterdir())
        assert not list((state / "quarantine").iterdir())
    assert len(listings) >= 3
    assert rewinds


@pytest.mark.parametrize("mismatch", ["untracked", "missing"])
def test_download_names_cross_checked_before_promotion(
    tmp_path, tls_material, monkeypatch, mismatch
):
    spool, state = tmp_path / "spool", tmp_path / "state"
    spool.mkdir()
    state.mkdir(mode=0o700)
    download = pull_module.download

    def inconsistent_download(client, job, staging, sizes, waiting):
        names = download(client, job, staging, sizes)
        if mismatch == "untracked":
            return []
        os.unlink(names[0], dir_fd=staging)
        return names

    monkeypatch.setattr(pull_module, "download", inconsistent_download)
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        report = escl_pull(
            sim.url,
            spool,
            state,
            pin=tls_material.fingerprint_sha256,
            mode="limits-only",
            poll_interval=0.005,
        )
    assert report.outcome == "failed", report
    assert report.reason == "transport_error"
    assert not list(spool.iterdir())
    assert not list((state / "downloads").iterdir())


def test_recovery_rewinds_hidden_batch_before_completing(tmp_path, tls_material, monkeypatch):
    spool, state = tmp_path / "spool", tmp_path / "state"
    spool.mkdir()
    state.mkdir(mode=0o700)

    def crash(point):
        if point == "promote-after-manifest":
            raise RuntimeError("simulated crash")

    scenario = e1_one_sheet()
    with EsclSimulator(scenario, tls_material) as sim:

        def run():
            return escl_pull(
                sim.url,
                spool,
                state,
                pin=tls_material.fingerprint_sha256,
                mode="limits-only",
                poll_interval=0.005,
            )

        with monkeypatch.context() as patch:
            patch.setattr(promote_move, "fault_point", crash)
            with pytest.raises(RuntimeError, match="simulated crash"):
                run()
        listdir, lseek = os.listdir, os.lseek
        consumed = set()

        def stale_listdir(fd):
            names = listdir(fd)
            if isinstance(fd, int):
                if fd in consumed:
                    return []
                consumed.add(fd)
            return names

        def rewind(fd, offset, whence):
            if offset == 0 and whence == os.SEEK_SET:
                consumed.discard(fd)
            return lseek(fd, offset, whence)

        monkeypatch.setattr(os, "listdir", stale_listdir)
        monkeypatch.setattr(os, "lseek", rewind)
        scenario.initial_adf_state = "ScannerAdfEmpty"
        report = run()
        assert report.outcome == "refused"
        (recovered,) = report.recovered
        assert recovered.state == "promoted"
        (batch,) = spool.iterdir()
        assert (batch / recovered.staging_name).read_bytes() == scenario.next_documents[0].data
        assert not list((state / "downloads").iterdir())
        assert not list((state / "quarantine").iterdir())
