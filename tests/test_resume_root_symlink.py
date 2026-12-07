"""A symlinked run root must not be resumed."""

import signal

from resume_helpers import assert_complete, cli, setup_run, snapshot

from iceshelf_capture.status import run_status


def test_status_and_resume_reject_symlink_root(tmp_path):
    paths, plan, out, _ = setup_run(tmp_path, 1)
    assert cli(paths, plan, out, fault="after-published-result.pdf").returncode == -signal.SIGKILL
    alias = tmp_path / "alias"
    alias.symlink_to(out, target_is_directory=True)
    before = snapshot(out)
    status = run_status(alias)
    assert (status.state, status.reason) == ("blocked", "not_a_run_directory")
    result = cli(paths, plan, alias, resume=True)
    assert result.returncode != 0, result.stderr
    assert snapshot(out) == before


def test_real_root_resumes(tmp_path):
    paths, plan, out, expected = setup_run(tmp_path, 1)
    assert cli(paths, plan, out, fault="after-published-result.pdf").returncode == -signal.SIGKILL
    result = cli(paths, plan, out, resume=True)
    assert result.returncode == 0, result.stderr
    assert_complete(out, expected)
