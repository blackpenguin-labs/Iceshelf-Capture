"""Pure completion-evidence state machine; timestamps use a caller-supplied monotonic clock."""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from iceshelf_capture import inotify_linux as ino
from iceshelf_capture.intake_snapshot import Identity


@dataclass(frozen=True)
class Candidate:
    state: Literal["writing", "closed", "unobserved"]
    since: float
    identity: Identity | None = None


class CompletionState:
    def __init__(self):
        self.files: dict[str, Candidate] = {}
        self.unobserved: set[tuple[int, int]] = set()
        self.withdrawn = 0

    def require_unobserved(self, identity: Identity) -> None:
        """Keep overflow uncertainty separate from later queued completion events."""
        self.unobserved.add(identity[:2])

    def is_unobserved(self, identity: Identity) -> bool:
        return identity[:2] in self.unobserved

    def handled_unobserved(self, identity: Identity) -> None:
        self.unobserved.discard(identity[:2])

    def retain_unobserved(self, identities: Iterable[Identity]) -> None:
        self.unobserved.intersection_update(identity[:2] for identity in identities)

    def event(self, mask: int, name: str, now: float, identity: Identity | None = None) -> None:
        if mask & ino.IN_Q_OVERFLOW:
            self.files = {n: Candidate("unobserved", now) for n in self.files}
            return
        if mask & (ino.IN_DELETE | ino.IN_MOVED_FROM):
            self.files.pop(name, None)
            self.withdrawn += 1
            return
        if mask & (ino.IN_CREATE | ino.IN_MODIFY):
            self.files[name] = Candidate("writing", now)
        if mask & (ino.IN_CLOSE_WRITE | ino.IN_MOVED_TO):
            self.files[name] = Candidate("closed", now, identity)
        elif mask & ino.IN_ATTRIB:
            old = self.files.get(name)
            if old is not None and old.state == "closed":
                self.files[name] = Candidate("closed", now, identity)

    def delay(self, now: float, quiet: float, interval: float) -> float:
        deadlines = [c.since + quiet for c in self.files.values() if c.state == "closed"]
        return max(0.0, min([interval, *(d - now for d in deadlines)]))
