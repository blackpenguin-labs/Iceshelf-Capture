"""The zone evaluation reports no wrong accepts and no wrong rejects (#9)."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from corpus.eval_zones import evaluate


@pytest.fixture(scope="module")
def metrics() -> dict:
    from corpus import eval_zones

    temporary_directory = eval_zones.tempfile.TemporaryDirectory
    scratch = []

    def tracked_directory(**kwargs):
        directory = temporary_directory(**kwargs)
        scratch.append(Path(directory.name))
        return directory

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(eval_zones, "tempfile", SimpleNamespace(TemporaryDirectory=tracked_directory))
        result = evaluate()
    assert len(scratch) == 1 and not scratch[0].exists()
    return result


def test_every_scenario_is_measured(metrics):
    names = [scenario["name"] for scenario in metrics["scenarios"]]
    assert len(names) == 11
    assert names[0] == "digital-form"
    assert "scan-harsh" in names
    assert "wrong-text-scan" in names and "wrong-codes-linear-digital" in names


def test_no_wrong_accepts_and_no_wrong_rejects_outside_harsh(metrics):
    """Every non-harsh scenario matches its truth; the harsh scan is reported, not asserted."""
    for scenario in metrics["scenarios"]:
        if scenario["harsh"]:
            continue
        assert scenario["ok"], scenario
    summary = metrics["summary"]
    assert summary["wrong_accepts"] == []
    assert summary["wrong_rejects"] == []


def test_registration_matches_the_truth_in_every_scenario(metrics):
    for scenario in metrics["scenarios"]:
        assert scenario["registration"] == scenario["truth"], scenario


def test_zone_locations_and_values(metrics):
    digital = next(item for item in metrics["scenarios"] if item["name"] == "digital-form")
    assert digital["zone_values_exact"] == {
        "amount": True,
        "customer_number": True,
        "iban": True,
        "invoice_date": True,
        "invoice_number": True,
        "reference": True,
    }
    assert metrics["summary"]["max_zone_error_pt"] <= metrics["zone_tolerance_pt"]
    rejected = [
        item["zone_observations"] for item in metrics["scenarios"] if item["truth"] == "rejected"
    ]
    assert rejected == [0] * len(rejected)


@pytest.fixture(scope="module")
def pack():
    from corpus.testpack import build

    return build()


def test_default_scratch_is_removed_on_error(monkeypatch):
    from corpus import eval_zones

    temporary_directory = eval_zones.tempfile.TemporaryDirectory
    scratch = []

    def tracked_directory(**kwargs):
        directory = temporary_directory(**kwargs)
        scratch.append(Path(directory.name))
        return directory

    def fail():
        raise RuntimeError("synthetic failure")

    monkeypatch.setattr(
        eval_zones, "tempfile", SimpleNamespace(TemporaryDirectory=tracked_directory)
    )
    monkeypatch.setattr(eval_zones, "build", fail)
    with pytest.raises(RuntimeError, match="synthetic failure"):
        evaluate()
    assert len(scratch) == 1 and not scratch[0].exists()


def test_an_existing_output_file_is_left_untouched(tmp_path, pack, monkeypatch):
    """The eval writes scenario PDFs with exclusive creation, never over a stray file."""
    from corpus import eval_zones

    monkeypatch.setattr(eval_zones, "build", lambda: pack)
    existing = tmp_path / "digital-form.pdf"
    existing.write_bytes(b"existing content")
    with pytest.raises(FileExistsError):
        evaluate(tmp_path)
    assert existing.read_bytes() == b"existing content"


def test_an_existing_output_symlink_is_never_followed(tmp_path, pack, monkeypatch):
    """Exclusive creation also fails for symlinks, so their targets stay untouched."""
    from corpus import eval_zones

    monkeypatch.setattr(eval_zones, "build", lambda: pack)
    target = tmp_path / "target.pdf"
    target.write_bytes(b"target content")
    (tmp_path / "digital-form.pdf").symlink_to(target)
    with pytest.raises(FileExistsError):
        evaluate(tmp_path)
    assert target.read_bytes() == b"target content"
    assert (tmp_path / "digital-form.pdf").is_symlink()
