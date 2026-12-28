"""One escl-pull run that a stop signal ends, and what its report must say."""

import json
import signal

from typer.testing import CliRunner

from iceshelf_capture.cli import app


def pull(sim, roots):
    args = ["escl-pull", sim.url, str(roots[0]), "--state", str(roots[1])]
    args += ["--pin", sim.tls.fingerprint_sha256]
    args += ["--isolation", "limits-only", "--poll-interval", "0.005"]
    result = CliRunner().invoke(app, args)
    report = json.loads(result.stdout)
    return result.exit_code, report, [r.method for r in sim.requests]


def assert_stopped(roots, signum, code, report):
    assert (code, report["outcome"], report["reason"]) == (4, "failed", "transport_error"), report
    message = f"Job interrupted by {signal.Signals(signum).name}."
    assert report["error"].startswith(message)
    assert report["error"].count(message) == 1
    assert report["receipt"] is None
    assert not list(roots[0].iterdir())
