"""Shared helpers of the readiness tests (#25)."""

from iceshelf_capture import isolation_linux, readiness, worker_runner
from iceshelf_capture.errors import IsolationError
from iceshelf_capture.models_readiness import Readiness
from tests.prerequisite_helpers import skip_or_fail

ENGINE_CHECKS = ("pdfium", "qpdf", "zxing")


def require_strict_host() -> None:
    """The readiness job always runs strict; hosts without the prerequisites skip locally."""
    try:
        isolation_linux.probe()
    except IsolationError:
        skip_or_fail("Strict isolation requires working bubblewrap namespaces and libseccomp")


def inject_fault(monkeypatch, operation: str) -> None:
    """Run the readiness job with one of the worker's own test faults (crash, sleep).

    The request still travels through the real launcher and worker with the readiness
    deadline. Like the other fault tests it runs ``limits-only``: the strict sandbox clears
    the environment, so a strict worker never sees the test flag and refuses every fault.
    """

    def run(request, *, mode, limits, **launch):
        assert mode == "strict"
        faulty = request.model_copy(update={"test_operation": operation})
        return worker_runner.run_worker(
            faulty, mode="limits-only", limits=limits, allow_test_operations=True, **launch
        )

    monkeypatch.setattr(readiness, "run_worker", run)


def summary(result: Readiness) -> list[tuple[str, int | None, str, str | None]]:
    return [(check.check, check.target, check.status, check.reason) for check in result.checks]
