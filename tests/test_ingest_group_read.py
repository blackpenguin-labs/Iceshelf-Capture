"""Opt-in group-readable store (issue #62): exact modes, umask independence, CLI flag."""

import os
import stat
from pathlib import Path

import pytest
import typer
from intake_helpers import PDF, ingest, make_dirs, put, put_batch
from typer.testing import CliRunner

from iceshelf_capture.cli import app
from iceshelf_capture.publication import sha256


@pytest.fixture
def strict_umask():
    previous = os.umask(0o077)
    try:
        yield
    finally:
        os.umask(previous)


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def store_modes(store: Path, intake_id: str) -> dict[str, int]:
    return {
        "root": mode(store),
        "staging": mode(store / "staging"),
        "originals": mode(store / "originals"),
        "intakes": mode(store / "intakes"),
        "original": mode(store / "originals" / sha256(PDF)),
        "record": mode(store / "intakes" / f"{intake_id}.json"),
        "ack": mode(store / "intakes" / f"{intake_id}.ack.json"),
        "lock": mode(store / "lock"),
    }


def test_group_read_modes_under_strict_umask(tmp_path, strict_umask):
    spool, store = make_dirs(tmp_path)
    put(spool, "scan.pdf")
    report = ingest(spool, store, group_read=True)
    assert report.acknowledged == report.secured
    assert store_modes(store, report.secured[0].intake_id) == {
        "root": 0o750,
        "staging": 0o700,
        "originals": 0o750,
        "intakes": 0o750,
        "original": 0o640,
        "record": 0o640,
        "ack": 0o640,
        "lock": 0o600,
    }
    assert os.listdir(store / "staging") == []


def test_group_read_batch_marker_and_files_are_0640(tmp_path, strict_umask):
    spool, store = make_dirs(tmp_path)
    other = PDF + b"% second\n"
    put_batch(spool, "batch", {"a.pdf": PDF, "b.pdf": other})
    ingest(spool, store, group_read=True)
    originals = list((store / "originals").iterdir())
    assert len(originals) == 3  # two files and the manifest
    assert {mode(path) for path in originals} == {0o640}


def test_default_modes_are_private(tmp_path):
    spool, store = make_dirs(tmp_path)
    put(spool, "scan.pdf")
    report = ingest(spool, store)
    assert store_modes(store, report.secured[0].intake_id) == {
        "root": 0o700,
        "staging": 0o700,
        "originals": 0o700,
        "intakes": 0o700,
        "original": 0o600,
        "record": 0o600,
        "ack": 0o600,
        "lock": 0o600,
    }


def test_existing_directories_are_not_chmodded(tmp_path, strict_umask):
    spool, store = make_dirs(tmp_path)
    store.mkdir(mode=0o700)
    (store / "originals").mkdir(mode=0o711)
    os.chmod(store, 0o700)
    os.chmod(store / "originals", 0o711)
    put(spool, "scan.pdf")
    ingest(spool, store, group_read=True)
    assert mode(store) == 0o700
    assert mode(store / "originals") == 0o711
    assert mode(store / "intakes") == 0o750
    assert mode(store / "staging") == 0o700


def test_inherited_setgid_bit_is_kept_on_new_directories(tmp_path, strict_umask):
    spool, store = make_dirs(tmp_path)
    store.mkdir()
    os.chmod(store, 0o2750)  # host setup: reader group on a setgid store root
    put(spool, "scan.pdf")
    ingest(spool, store, group_read=True)
    full = stat.S_IMODE((store / "intakes").stat().st_mode) | (
        (store / "intakes").stat().st_mode & stat.S_ISGID
    )
    assert full == 0o2750
    assert (store / "originals").stat().st_mode & stat.S_ISGID


def test_existing_group_readable_store_is_not_tightened(tmp_path):
    spool, store = make_dirs(tmp_path)
    put(spool, "scan.pdf")
    ingest(spool, store, group_read=True)
    put(spool, "again.pdf", PDF + b"% again\n")
    ingest(spool, store)  # a later run without the flag keeps the directories as they are
    assert (mode(store), mode(store / "intakes")) == (0o750, 0o750)


@pytest.mark.parametrize("command", ["ingest", "watch"])
def test_cli_accepts_group_read_flag(command):
    # The registered options, not the rendered help: CI renders help with ANSI styling.
    group = typer.main.get_command(app)
    options = {opt for param in group.commands[command].params for opt in param.opts}
    assert "--group-read" in options


def test_cli_ingest_with_group_read_makes_the_store_group_readable(tmp_path, strict_umask):
    spool, store = make_dirs(tmp_path)
    put(spool, "scan.pdf")
    result = CliRunner().invoke(
        app, ["ingest", str(spool), "--store", str(store), "--min-age", "0", "--group-read"]
    )
    assert result.exit_code == 0, result.output
    assert mode(store / "intakes") == 0o750
    assert {mode(path) for path in (store / "originals").iterdir()} == {0o640}
