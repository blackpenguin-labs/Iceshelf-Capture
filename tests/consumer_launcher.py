"""Test-only launcher of the reference consumer; never installed as an entry point (#188).

It ends the process at one named boundary, as a crash or a lost lease would:
``ICESHELF_CAPTURE_FAULT_POINT`` names a durable step inside Capture's Apply
(``resume.fault_point``), ``HOST_FAULT_POINT`` a checkpoint of the host's own steps.
"""

import os
import signal
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from examples import neutral_consumer  # noqa: E402
from iceshelf_capture import journal, resume  # noqa: E402


def checkpoint(name: str) -> None:
    if os.environ.get("HOST_FAULT_POINT") == name:
        os.kill(os.getpid(), signal.SIGKILL)


if os.environ.get("HOST_PAUSE_BEFORE_STARTED") == "1":
    append = resume.append_record

    def pause_before_started(directory, record):
        if isinstance(record, journal.Started):
            print("before-started", flush=True)
            if sys.stdin.buffer.read(1) != b"1":
                sys.exit(2)
        append(directory, record)

    resume.append_record = pause_before_started


resume._ALLOW_FAULT_POINTS = True
neutral_consumer.checkpoint = checkpoint
sys.exit(neutral_consumer.main())
