"""A strict worker stopped by the CPU limit is reported as RESOURCE_LIMIT.

Under strict isolation the worker runs inside bubblewrap, which exits with 128+signal instead of
re-raising the signal, so the parent sees a positive return code (152 for SIGXCPU).
"""

import os
import subprocess
import sys
import zlib
from dataclasses import replace

import pikepdf
import pytest

from iceshelf_capture import isolation_linux, limits, recognition, worker_runner
from iceshelf_capture.errors import IsolationError
from iceshelf_capture.models_recognition import OCRRules, RecognitionProfile
from iceshelf_capture.worker_protocol import WorkerRequest

SMALL = replace(limits.DEFAULT_LIMITS, cpu_seconds_soft=1, cpu_seconds_hard=2)


BODIES = {
    "cpu": "import resource\nresource.setrlimit(resource.RLIMIT_CPU, (1, 2))\nwhile True: pass",
    "abort": "import os, signal\nos.kill(os.getpid(), signal.SIGABRT)",
}


def _code(mode, body):
    """Classification of a child that dies of `body`, with or without bubblewrap.

    Test operations cannot be injected under strict (the sandbox clears the environment that
    gates them), so the real return code is produced here and handed to the real classifier.
    """
    argv = [sys.executable, "-I", "-B", "-c", BODIES[body]]
    if mode == "strict":
        isolation_linux.probe()
        argv = isolation_linux.sandbox_command(argv, read_only_files={}, writable_files={})
    returncode = subprocess.run(argv, capture_output=True, timeout=60).returncode
    request = WorkerRequest(operation="inventory", input_path="/job/input.pdf")
    with pytest.raises(IsolationError) as caught:
        worker_runner._classify(b"", returncode, request)
    return caught.value.code, returncode


def _noise_pdf(path):
    """A 5000x5000 noise image page: Tesseract needs far more than 1 s of CPU for it."""
    size = 5000
    document = pikepdf.new()
    image = pikepdf.Stream(document, zlib.compress(os.urandom(size * size // 8)))
    image.Type, image.Subtype = pikepdf.Name.XObject, pikepdf.Name.Image
    image.Width = image.Height = size
    image.ColorSpace, image.BitsPerComponent = pikepdf.Name.DeviceGray, 1
    image.Filter = pikepdf.Name.FlateDecode
    page = document.add_blank_page(page_size=(1200, 1200))
    page.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im0=image))
    page.Contents = pikepdf.Stream(document, b"q 1200 0 0 1200 0 0 cm /Im0 Do Q")
    document.save(path)


def test_control_limits_only_cpu_limit_is_resource_limit():
    # Contrast: without bubblewrap the signal reaches the parent as a negative return code.
    assert _code("limits-only", "cpu")[0] == "RESOURCE_LIMIT"


def test_control_strict_abort_is_worker_crash():
    assert _code("strict", "abort")[0] == "WORKER_CRASH"


def test_strict_cpu_limit_is_resource_limit():
    code, returncode = _code("strict", "cpu")
    assert code == "RESOURCE_LIMIT", (
        f"strict child killed by the CPU limit (return code {returncode}) was classified "
        f"as {code}, expected RESOURCE_LIMIT"
    )


@pytest.mark.tessdata
def test_strict_recognize_marks_the_cpu_limited_page_incomplete(tmp_path, monkeypatch):
    monkeypatch.setattr(limits, "DEFAULT_LIMITS", SMALL)
    source = tmp_path / "noise.pdf"
    _noise_pdf(source)
    profile = RecognitionProfile(name="t", revision=1, dpi=300, ocr=OCRRules(languages=("deu",)))
    try:
        observations = recognition.recognize_pdf(source, profile, isolation="strict")
    except IsolationError as error:
        pytest.fail(f"strict recognize_pdf raised {error.code} instead of an incomplete page")
    sources = [o for o in observations.observations if o.kind == "text_source"]
    assert [s.text_source.status for s in sources] == ["incomplete"]
    assert sources[0].review == ("RESOURCE_LIMIT",)
