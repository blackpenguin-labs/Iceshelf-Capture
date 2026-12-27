"""SIGTERM ends a command like SIGINT: no staging directory and no worker stays behind (#66)."""

import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import typer
from PIL import Image
from typer.testing import CliRunner

from corpus.testpack import SEPARATOR_VALUE
from iceshelf_capture import cli
from iceshelf_capture.models_recognition import CodeRules, RecognitionProfile
from tests.test_proposals import observations, pdf

COMMAND = [sys.executable, "-c", "from iceshelf_capture.cli import app; app()"]


def descendants(pid):
    found, pending = set(), [pid]
    while pending:
        for task in Path(f"/proc/{pending.pop()}/task").glob("*/children"):
            try:
                children = [int(child) for child in task.read_text().split()]
            except OSError:
                continue
            found.update(children)
            pending.extend(children)
    return found


def wait_for(condition, seconds=30):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if value := condition():
            return value
        time.sleep(0.005)
    pytest.fail("The expected state was not reached in time.")


@pytest.mark.parametrize(("number", "status"), [(signal.SIGTERM, 143), (signal.SIGINT, 130)])
def test_a_stop_signal_during_a_worker_leaves_nothing_behind(tmp_path, number, status):
    page = Image.effect_noise((2480, 3508), 90)
    source = tmp_path / "scan.pdf"
    page.save(source, format="PDF", resolution=300, save_all=True, append_images=[page] * 3)
    profile = RecognitionProfile(
        name="codes", revision=1, dpi=300, codes=CodeRules(symbologies=("QRCode", "DataMatrix"))
    )
    (tmp_path / "profile.json").write_text(json.dumps(profile.model_dump(mode="json")))
    staging = tmp_path / "staging"
    staging.mkdir()
    arguments = ["recognize", str(source), "--profile", str(tmp_path / "profile.json")]
    process = subprocess.Popen(
        [*COMMAND, *arguments, "--output", str(tmp_path / "out.json")],
        env={**os.environ, "TMPDIR": str(staging)},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        workers = wait_for(lambda: list(staging.iterdir()) and descendants(process.pid))
        process.send_signal(number)
        process.communicate(timeout=30)
    finally:
        process.kill()
        process.wait()
    assert process.returncode == status
    assert list(staging.iterdir()) == []
    assert not (tmp_path / "out.json").exists()
    wait_for(lambda: not any(Path(f"/proc/{pid}").exists() for pid in workers))


def test_the_handler_is_installed_only_while_a_command_runs():
    app, seen = typer.Typer(), []
    app.callback()(cli.main)
    app.command("probe")(lambda: seen.append(signal.getsignal(signal.SIGTERM)))
    previous = signal.signal(signal.SIGTERM, signal.SIG_DFL)
    try:
        assert CliRunner().invoke(app, ["probe"]).exit_code == 0
        assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        assert CliRunner().invoke(app, ["probe"]).exit_code == 0
        assert signal.getsignal(signal.SIGTERM) is signal.SIG_IGN
    finally:
        signal.signal(signal.SIGTERM, previous)
    assert seen == [cli._terminate, signal.SIG_IGN]


@pytest.mark.parametrize("linked", ["proposal.json", "layout.json"])
def test_a_stop_signal_between_the_two_proposal_files_never_leaves_half_a_pair(
    tmp_path, monkeypatch, request, linked
):
    codes = CodeRules(symbologies=("QRCode",), separator_values=(SEPARATOR_VALUE,))
    profile = RecognitionProfile(name="separators", revision=1, codes=codes)
    source = pdf(tmp_path, 2)
    observed = observations(source, profile, [(SEPARATOR_VALUE,), ()])
    (tmp_path / "observations.json").write_text(observed.model_dump_json())
    (tmp_path / "profile.json").write_text(profile.model_dump_json())
    # The system may deliver the signal to any thread, so blocking it in this one is not enough.
    done = threading.Event()
    bystander = threading.Thread(target=done.wait)
    bystander.start()
    request.addfinalizer(lambda: (done.set(), bystander.join()))
    link = os.link

    def link_then_stop(temporary, path, **options):
        link(temporary, path, **options)
        if Path(path).name == linked:
            signal.pthread_kill(bystander.ident, signal.SIGTERM)
            time.sleep(0.05)

    monkeypatch.setattr(os, "link", link_then_stop)
    arguments = ["--observations", "observations.json", "--profile", "profile.json"]
    outputs = ["--output", "proposal.json", "--layout", "layout.json"]
    monkeypatch.chdir(tmp_path)
    before = set(tmp_path.iterdir())
    result = CliRunner().invoke(cli.app, ["propose", str(source), *arguments, *outputs])
    assert result.exit_code == 143, result.output
    assert {path.name for path in set(tmp_path.iterdir()) - before} in (
        set(),
        {"proposal.json", "layout.json"},
    )
    assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL
