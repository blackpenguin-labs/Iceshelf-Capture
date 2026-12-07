"""Status and resume must reach the same verdict for the same output directory."""

import signal

from resume_helpers import cli, setup_run

from iceshelf_capture.journal import read_journal
from iceshelf_capture.status import run_status


def crash(tmp_path, schema, boundary):
    paths, plan, out, expected = setup_run(tmp_path, schema)
    result = cli(paths, plan, out, fault=boundary)
    assert result.returncode == -signal.SIGKILL, result.stderr
    return paths, plan, out


def test_stray_single_input_temp_in_batch_run_blocks_both(tmp_path):
    # plan/3 never produces result.pdf; its temp name is not a leftover of this run.
    paths, plan, out = crash(tmp_path, 3, "after-started")
    (out / "result.pdf.tmp").write_bytes(b"stray")
    assert run_status(out).state == "blocked"
    resumed = cli(paths, plan, out, resume=True)
    assert resumed.returncode != 0
    assert "unexpected file" in resumed.stderr
    assert (out / "result.pdf.tmp").read_bytes() == b"stray"


def test_unrecorded_batch_temp_is_resumable_for_both(tmp_path):
    paths, plan, out = crash(tmp_path, 3, "after-temp-result-1.pdf")
    assert (out / "result-1.pdf.tmp").exists()
    assert "result-1.pdf" not in read_journal(out).staged
    assert run_status(out).state == "resumable"
    resumed = cli(paths, plan, out, resume=True)
    assert resumed.returncode == 0, resumed.stderr
    assert run_status(out).state == "complete"


def test_linked_file_with_wrong_bytes_is_never_adopted(tmp_path):
    for schema, name in ((1, "result.pdf"), (3, "result-1.pdf")):
        base = tmp_path / f"s{schema}"
        base.mkdir()
        paths, plan, out = crash(base, schema, f"after-linked-{name}")
        target = out / name
        data = target.read_bytes()
        target.unlink()
        target.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
        assert run_status(out).state == "blocked"
        resumed = cli(paths, plan, out, resume=True)
        assert resumed.returncode != 0
        assert not (out / "COMPLETE").exists()
