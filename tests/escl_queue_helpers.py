"""Synthetic queue fixtures: device config and request files."""

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path

from iceshelf_capture.escl_queue import run_queue

OPTIONS = {"duplex": False, "resolution": 300, "color": "grayscale"}


def write_config(path: Path, sim, *, duplex=True, resolutions=(200, 300), colors=("grayscale",)):
    path.write_text(
        json.dumps(
            {
                "schema_version": "escl-devices/1",
                "devices": {
                    "office": {
                        "url": sim.url,
                        "pin": sim.tls.fingerprint_sha256,
                        "allowed": {
                            "duplex": duplex,
                            "resolutions": list(resolutions),
                            "colors": list(colors),
                        },
                    }
                },
            }
        )
    )
    return path


def request_body(file_id, **overrides):
    body = {
        "schema_version": "escl-request/1",
        "request_id": file_id,
        "device": "office",
        "options": dict(OPTIONS),
        "created_at": datetime.now(UTC).isoformat(),
    }
    body.update(overrides)
    return body


def submit(requests: Path, request_id=None, **overrides) -> str:
    request_id = request_id or str(uuid.uuid4())
    (requests / f"{request_id}.json").write_text(json.dumps(request_body(request_id, **overrides)))
    return request_id


class Layout:
    """Requests, results, spool, state, and config directories under one temporary root."""

    def __init__(self, root: Path):
        self.requests, self.results = root / "requests", root / "results"
        self.spool, self.state = root / "spool", root / "state"
        for path in (self.requests, self.results, self.spool):
            path.mkdir()
        self.state.mkdir(mode=0o700)
        self.config = root / "devices.json"
        self.seen: list = []

    def run(self, **kwargs):
        options = {"mode": "limits-only", "poll_interval": 0.005}
        run_queue(
            self.requests,
            self.results,
            self.spool,
            self.state,
            self.config,
            once=kwargs.pop("once", True),
            on_result=self.seen.append,
            pull_options=options,
            **kwargs,
        )

    def result(self, request_id: str) -> dict:
        return json.loads((self.results / f"{request_id}.json").read_text())

    def done(self) -> list[str]:
        return sorted(p.name for p in (self.requests / "done").iterdir())

    def batches(self) -> list[Path]:
        return sorted(self.spool.glob("scan-*"))
