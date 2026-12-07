"""Unit tests for the journal/1 record format, state derivation, and the writer lock."""

import multiprocessing

import pytest

from iceshelf_capture.errors import CaptureError
from iceshelf_capture.journal import (
    Completed,
    Published,
    Staged,
    Started,
    append_record,
    journal_path,
    read_journal,
    writer_lock,
)

H1, H2, H3 = "1" * 64, "2" * 64, "3" * 64
START = Started(
    plan_schema="plan/3",
    plan_digest=H1,
    input_sha256=(H2, H2),
    engine_versions={"pikepdf": "x"},
    isolation="strict",
    limits={"file_size_bytes": 1024.0},
    artifacts=("result-1.pdf", "result-2.pdf", "plan.json", "manifest.json", "COMPLETE"),
)


def write(output_dir, *records):
    (output_dir / ".spcap").mkdir(exist_ok=True)
    for record in records:
        append_record(output_dir, record)


def test_round_trip_and_state(tmp_path):
    write(
        tmp_path,
        START,
        Staged(name="result-1.pdf", sha256=H3, size_bytes=10),
        Published(name="result-1.pdf", sha256=H3),
        Staged(name="result-2.pdf", sha256=H2, size_bytes=5),
    )
    state = read_journal(tmp_path)
    assert state.started == START
    assert state.started.limits == {"file_size_bytes": 1024.0}
    assert set(state.staged) == {"result-1.pdf", "result-2.pdf"}
    assert set(state.published) == {"result-1.pdf"}
    assert state.completed is None
    append_record(tmp_path, Completed(receipt_sha256=H1))
    assert read_journal(tmp_path).completed is not None


def test_torn_final_line_is_ignored(tmp_path):
    write(tmp_path, START, Staged(name="result-1.pdf", sha256=H3, size_bytes=1))
    with journal_path(tmp_path).open("ab") as stream:
        stream.write(b'{"schema_version":"journal/1","event":"publ')
    state = read_journal(tmp_path)
    assert state.published == {}


@pytest.mark.parametrize(
    "records",
    [
        (),
        (Staged(name="result-1.pdf", sha256=H3, size_bytes=1),),
        (START, START),
        (START, Published(name="result-1.pdf", sha256=H3)),
        (
            START,
            Staged(name="result-1.pdf", sha256=H3, size_bytes=1),
            Published(name="result-1.pdf", sha256=H2),
        ),
        (
            START,
            Staged(name="result-1.pdf", sha256=H3, size_bytes=1),
            Published(name="result-1.pdf", sha256=H3),
            Published(name="result-1.pdf", sha256=H3),
        ),
        (START, Completed(receipt_sha256=H1), Staged(name="x.pdf", sha256=H3, size_bytes=1)),
    ],
)
def test_inconsistent_journals_block(tmp_path, records):
    write(tmp_path, *records)
    with pytest.raises(CaptureError, match="Resume blocked"):
        read_journal(tmp_path)


def test_invalid_line_and_bad_names_block(tmp_path):
    write(tmp_path, START)
    with journal_path(tmp_path).open("ab") as stream:
        stream.write(b'{"schema_version":"journal/1","event":"staged","name":"../x",')
        stream.write(b'"sha256":"' + H3.encode() + b'","size_bytes":1}\n')
    with pytest.raises(CaptureError, match="invalid"):
        read_journal(tmp_path)


def test_missing_journal_and_symlinked_journal_block(tmp_path):
    with pytest.raises(CaptureError, match="missing"):
        read_journal(tmp_path)
    (tmp_path / ".spcap").mkdir()
    target = tmp_path / "elsewhere.jsonl"
    target.write_text("")
    journal_path(tmp_path).symlink_to(target)
    with pytest.raises(CaptureError, match="missing"):
        read_journal(tmp_path)


def _try_lock(path, queue):
    try:
        with writer_lock(path):
            queue.put("acquired")
    except CaptureError:
        queue.put("blocked")


def test_writer_lock_blocks_a_second_process_and_releases(tmp_path):
    queue = multiprocessing.get_context("spawn").Queue()
    with writer_lock(tmp_path):
        process = multiprocessing.get_context("spawn").Process(
            target=_try_lock, args=(tmp_path, queue)
        )
        process.start()
        process.join(30)
        assert queue.get(timeout=15) == "blocked"
    process = multiprocessing.get_context("spawn").Process(target=_try_lock, args=(tmp_path, queue))
    process.start()
    process.join(30)
    assert queue.get(timeout=15) == "acquired"
