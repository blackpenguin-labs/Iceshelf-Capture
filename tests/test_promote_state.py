"""Completion evidence with a fake monotonic clock; no filesystem or parser needed."""

from iceshelf_capture import inotify_linux as ino
from iceshelf_capture.promote_state import CompletionState

IDENTITY = (1, 2, 3, 4, 5)


def test_open_bursts_never_become_closed_despite_long_pauses():
    state = CompletionState()
    for now, event in [(0, ino.IN_CREATE), (1, ino.IN_MODIFY), (90, ino.IN_MODIFY)]:
        state.event(event, "scan", now, IDENTITY)
        assert state.files["scan"].state == "writing"
        assert state.delay(now + 40, 30, 60) == 60
    state.event(ino.IN_CLOSE_WRITE, "scan", 91, IDENTITY)
    assert state.delay(100, 30, 60) == 21
    assert state.delay(121, 30, 60) == 0


def test_close_then_delete_within_one_second():
    state = CompletionState()
    state.event(ino.IN_CLOSE_WRITE, "scan", 0, IDENTITY)
    state.event(ino.IN_DELETE, "scan", 0.5)
    assert not state.files and state.withdrawn == 1


def test_modify_after_close_requires_another_close():
    state = CompletionState()
    state.event(ino.IN_CLOSE_WRITE, "scan", 0, IDENTITY)
    state.event(ino.IN_MODIFY, "scan", 1, IDENTITY)
    assert state.files["scan"].state == "writing"
    assert state.delay(100, 30, 60) == 60
    state.event(ino.IN_CLOSE_WRITE, "scan", 101, IDENTITY)
    assert state.delay(102, 30, 60) == 29


def test_attrib_refreshes_identity_and_quiet_period():
    state = CompletionState()
    state.event(ino.IN_CLOSE_WRITE, "scan", 0, IDENTITY)
    changed = (1, 2, 3, 6, 7)
    state.event(ino.IN_ATTRIB, "scan", 29, changed)
    assert state.files["scan"].identity == changed
    assert state.delay(30, 30, 60) == 29


def test_atomic_arrival_rename_away_and_overflow():
    state = CompletionState()
    state.event(ino.IN_MOVED_TO, "scan", 0, IDENTITY)
    assert state.files["scan"].state == "closed"
    state.event(ino.IN_MOVED_FROM, "scan", 1)
    assert not state.files and state.withdrawn == 1
    state.event(ino.IN_CLOSE_WRITE, "a", 2, IDENTITY)
    state.event(ino.IN_CREATE, "b", 2)
    state.event(ino.IN_Q_OVERFLOW, "", 3)
    assert {c.state for c in state.files.values()} == {"unobserved"}


def test_unobserved_obligation_survives_close_and_in_place_changes():
    state = CompletionState()
    state.require_unobserved(IDENTITY)
    changed = (1, 2, 30, 40, 50)
    state.event(ino.IN_CLOSE_WRITE, "scan", 1, changed)
    assert state.files["scan"].state == "closed"
    assert state.is_unobserved(changed)
    state.require_unobserved(changed)  # Repeated overflow cannot release it.
    assert state.is_unobserved(IDENTITY)
    state.handled_unobserved(changed)
    assert not state.is_unobserved(changed)


def test_unobserved_obligation_distinguishes_replacement_and_disappearance():
    state = CompletionState()
    replacement = (1, 20, 3, 4, 5)
    state.require_unobserved(IDENTITY)
    assert not state.is_unobserved(replacement)
    state.require_unobserved(replacement)
    state.handled_unobserved(IDENTITY)  # An older move cannot clear a new obligation.
    assert state.is_unobserved(replacement)
    state.retain_unobserved([])
    assert not state.unobserved
