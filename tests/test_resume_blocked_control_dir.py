"""A run that status reports as blocked is rejected by resume and stays unchanged."""

import errno
import os
import shutil
import signal
from pathlib import Path

import pytest
from resume_helpers import cli, setup_run
from test_textlayer import layer_run  # noqa: F401  (module fixture)

from iceshelf_capture.artifact_store import ArtifactKey, ArtifactStore
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.errors import CaptureError, IsolationError
from iceshelf_capture.execution import apply_plan
from iceshelf_capture.journal import read_journal
from iceshelf_capture.plan_io import parse_plan
from iceshelf_capture.resume import Run, run_context
from iceshelf_capture.status import run_status
from iceshelf_capture.textlayer_execution import apply_textlayer_plan


def _extra_file(run, scratch):
    (run / ".spcap" / "journal.jsonl.bak").write_bytes(b"x")


def _extra_symlink(run, scratch):
    (scratch / "target").write_bytes(b"x")
    (run / ".spcap" / "extra").symlink_to(scratch / "target")


def _symlinked_store(run, scratch):
    (scratch / "store").mkdir()
    (run / ".spcap" / "artifacts").symlink_to(scratch / "store", target_is_directory=True)


def _stray_blob(run, scratch):
    (run / ".spcap" / "artifacts").mkdir()
    (run / ".spcap" / "artifacts" / "stray").write_bytes(b"x")


def _bad_index(run, scratch):
    (run / ".spcap" / "artifacts").mkdir()
    (run / ".spcap" / "artifacts" / "index.jsonl").write_bytes(b"{bad}\n")


def _lock_directory(run, scratch):
    (run / ".spcap" / "lock").unlink(missing_ok=True)
    (run / ".spcap" / "lock").mkdir()


def _lock_symlink(run, scratch):
    (run / ".spcap" / "lock").unlink(missing_ok=True)
    (scratch / "lock").write_bytes(b"")
    (run / ".spcap" / "lock").symlink_to(scratch / "lock")


MUTATIONS = [
    _extra_file,
    _extra_symlink,
    _symlinked_store,
    _stray_blob,
    _bad_index,
    _lock_directory,
    _lock_symlink,
]


def _listing(root):
    """Name, inode, size, times, and content or link target of everything below root."""
    rows = {}
    for path in sorted(root.rglob("*")):
        info = path.lstat()
        content = (
            os.readlink(path)
            if path.is_symlink()
            else path.read_bytes()
            if path.is_file()
            else None
        )
        size = info.st_size if path.is_symlink() or path.is_file() else None
        rows[str(path.relative_to(root))] = (info.st_ino, info.st_mode, size, content)
    return rows


def _resume(paths, plan_path, run):
    plan = parse_plan(plan_path.read_bytes())
    try:
        if len(paths) == 1:
            apply_plan(plan, paths[0], run, resume=True)
        else:
            apply_batch_plan(plan, paths, run, resume=True)
    except (CaptureError, IsolationError) as error:
        return error.code
    return "SUCCESS"


@pytest.fixture(scope="module", params=[2, 3], ids=["plan-2", "plan-3"])
def interrupted(request, tmp_path_factory):
    paths, plan, out, _ = setup_run(tmp_path_factory.mktemp("interrupted"), request.param)
    result = cli(paths, plan, out, fault="before-complete")
    assert result.returncode == -signal.SIGKILL, result.stderr
    assert not (out / "COMPLETE").exists()
    return paths, plan, out


@pytest.fixture
def run(interrupted, tmp_path):
    copy = tmp_path / "out"
    shutil.copytree(interrupted[2], copy, symlinks=True)
    return copy


def test_the_same_run_without_the_extra_entry_is_resumed(interrupted, run):
    assert run_status(run).state == "resumable"
    assert _resume(*interrupted[:2], run) == "SUCCESS"
    assert run_status(run).state == "complete"


@pytest.mark.parametrize("mutate", MUTATIONS, ids=lambda f: f.__name__.strip("_"))
def test_resume_rejects_a_blocked_run_and_changes_nothing(interrupted, run, tmp_path, mutate):
    mutate(run, tmp_path)
    assert run_status(run).state == "blocked"
    before = _listing(run)
    assert _resume(*interrupted[:2], run) == "RUN_BLOCKED"
    assert _listing(run) == before


def _extra_output(run, scratch):
    (run / "foreign.txt").write_bytes(b"x")


def _changed_output(run, scratch):
    (run / "plan.json").write_bytes(b"{}")


@pytest.mark.parametrize(
    "mutate",
    [_extra_file, _extra_output, _changed_output],
    ids=lambda f: f.__name__.strip("_"),
)
def test_a_missing_lock_file_is_not_created_in_a_blocked_run(interrupted, run, tmp_path, mutate):
    (run / ".spcap" / "lock").unlink()
    mutate(run, tmp_path)
    assert run_status(run).state == "blocked"
    before = _listing(run)
    assert _resume(*interrupted[:2], run) == "RUN_BLOCKED"
    assert _listing(run) == before


def test_a_missing_lock_file_does_not_block_a_resumable_run(interrupted, run):
    (run / ".spcap" / "lock").unlink()
    assert run_status(run).state == "resumable"
    assert _resume(*interrupted[:2], run) == "SUCCESS"
    assert run_status(run).state == "complete"


def test_an_unreadable_artifact_blob_blocks_resume_like_status(interrupted, run, monkeypatch):
    # Permission bits do not bind root, so the refused read is simulated in the store.
    store = ArtifactStore(run)
    key = ArtifactKey(
        input_sha256="0" * 64,
        page_number=1,
        operation="test",
        engine_version="1",
        params_digest="0" * 64,
    )
    store.append(key, store.put(b"blob"))
    assert run_status(run).state == "resumable"

    def refused(self, sha256):
        raise PermissionError(errno.EACCES, "refused")

    monkeypatch.setattr(ArtifactStore, "get", refused)
    assert run_status(run).reason == "io_error"
    before = _listing(run)
    assert _resume(*interrupted[:2], run) == "RUN_BLOCKED"
    assert _listing(run) == before


@pytest.mark.parametrize("locked", (True, False), ids=("lock", "no-lock"))
def test_an_unreadable_journal_blocks_resume_like_status(interrupted, run, monkeypatch, locked):
    if not locked:
        (run / ".spcap" / "lock").unlink()
    before = _listing(run)
    journal, real_open = run / ".spcap" / "journal.jsonl", os.open

    def refused(path, *args, **kwargs):
        if Path(path) == journal:
            raise PermissionError(errno.EACCES, "refused")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", refused)
    assert run_status(run).reason == "io_error"
    assert _resume(*interrupted[:2], run) == "RUN_BLOCKED"
    monkeypatch.undo()
    assert _listing(run) == before


@pytest.mark.parametrize("name", (".", ".spcap", ".spcap/journal.jsonl", ". (listing)"))
@pytest.mark.parametrize("locked", (True, False), ids=("lock", "no-lock"))
def test_an_inaccessible_run_blocks_resume_like_status(interrupted, run, monkeypatch, locked, name):
    """Missing search or read permission refuses the metadata of an entry or the listing."""
    if not locked:
        (run / ".spcap" / "lock").unlink()
    before = _listing(run)
    refused_path = run / name.removesuffix(" (listing)")

    def refuse(real):
        def call(path, *args, **kwargs):
            if isinstance(path, (str, os.PathLike)) and Path(path) == refused_path:
                raise PermissionError(errno.EACCES, "refused")
            return real(path, *args, **kwargs)

        return call

    for call in ("listdir", "scandir") if name.endswith("(listing)") else ("stat", "lstat"):
        monkeypatch.setattr(os, call, refuse(getattr(os, call)))
    assert run_status(run).state == "blocked"
    assert _resume(*interrupted[:2], run) == "RUN_BLOCKED"
    monkeypatch.undo()
    assert _listing(run) == before


@pytest.mark.parametrize("calls", (("stat",), ("open",), ("listdir", "scandir")), ids="-".join)
def test_access_lost_after_the_first_checks_still_blocks(run, monkeypatch, calls):
    identity, before = read_journal(run).started, _listing(run)
    names = set(identity.artifacts) - {"plan.json", "manifest.json", "features.json", "COMPLETE"}

    def refuse(real):
        def refused(path, *args, **kwargs):
            if isinstance(path, (str, os.PathLike)) and Path(path).is_relative_to(run):
                raise PermissionError(errno.EACCES, "refused")
            return real(path, *args, **kwargs)

        return refused

    for call in calls:
        monkeypatch.setattr(os, call, refuse(getattr(os, call)))
    with pytest.raises(CaptureError) as error, run_context(run, True, identity, names):
        pass
    assert error.value.code == "RUN_BLOCKED"
    monkeypatch.undo()
    assert _listing(run) == before


@pytest.mark.tessdata
@pytest.mark.parametrize("mutate", MUTATIONS, ids=lambda f: f.__name__.strip("_"))
def test_textlayer_resume_uses_the_same_check(layer_run, tmp_path, monkeypatch, mutate):  # noqa: F811
    _, _, run, observation, plan, _, _ = layer_run
    target = tmp_path / "interrupted"
    original = Run.json

    def stop_before_complete(self, name, value):
        if name == "COMPLETE":
            raise CaptureError("test interruption")
        original(self, name, value)

    with monkeypatch.context() as patch:
        patch.setattr(Run, "json", stop_before_complete)
        with pytest.raises(CaptureError, match="test interruption"):
            apply_textlayer_plan(plan, run, [observation], target)
    assert run_status(target).state == "resumable"
    mutate(target, tmp_path)
    assert run_status(target).state == "blocked"
    before = _listing(target)
    with pytest.raises(CaptureError) as caught:
        apply_textlayer_plan(plan, run, [observation], target, resume=True)
    assert caught.value.code == "RUN_BLOCKED"
    assert _listing(target) == before
