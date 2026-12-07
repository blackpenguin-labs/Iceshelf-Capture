"""Regression tests for review fixes on the branch-only OCR implementation."""

from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from iceshelf_capture import recognition
from iceshelf_capture.models_recognition import OCRRules, RecognitionProfile

pytestmark = pytest.mark.tessdata


def test_overflow_is_complete_and_cached(source, tmp_path, monkeypatch):
    from iceshelf_capture import native_recognition, native_tesseract
    from iceshelf_capture.worker_protocol import WorkerSuccess

    monkeypatch.setattr(native_tesseract, "MAX_LINES", 0)
    original = recognition.run_worker
    calls = []

    def run(request, **kwargs):
        if request.operation == "recognize":
            calls.append(request.pages)
            return WorkerSuccess(result=native_recognition.recognize(request))
        return original(request, **kwargs)

    monkeypatch.setattr(recognition, "run_worker", run)
    profile = RecognitionProfile(
        name="overflow", revision=1, ocr=OCRRules(languages=("deu",), pages="all")
    )
    store = tmp_path / "store"
    result = recognition.recognize_pdf(source, profile, store=store)
    sources = [o for o in result.observations if o.text_source]
    assert all(o.text_source.status == "complete" and o.review for o in sources)
    calls.clear()
    assert recognition.recognize_pdf(source, profile, store=store) == result
    assert calls == []


@pytest.mark.parametrize("corruption", ["kind", "binding", "missing", "schema", "json", "engine"])
def test_bad_cache_is_miss(source, tmp_path, monkeypatch, corruption):
    import json

    from iceshelf_capture.artifact_store import ArtifactStore
    from iceshelf_capture.journal import writer_lock

    profile = RecognitionProfile(
        name="cache", revision=1, ocr=OCRRules(languages=("deu",), pages="all")
    )
    root = tmp_path / "store"
    original = recognition.recognize_pdf(source, profile, store=root)
    store = ArtifactStore(root)
    entry = store.entries()[0]
    payload = json.loads(store.get(entry.sha256))
    if corruption == "kind":
        forged = dict(payload["observations"][0], kind="code", text_source=None, value="forged")
        payload["observations"].append(forged)
    elif corruption == "binding":
        payload["profile_sha256"] = "0" * 64
    elif corruption == "missing":
        payload["observations"] = []
    elif corruption == "engine":
        payload["observations"][0]["engine"]["version"] = "forged"
    elif corruption == "schema":
        payload["unexpected"] = True
    blob = b"not json" if corruption == "json" else json.dumps(payload).encode()
    with writer_lock(root):
        store.append(entry.key, store.put(blob))
    calls = []
    run = recognition.run_worker

    def record(request, **kwargs):
        if request.operation == "recognize":
            calls.extend(request.pages)
        return run(request, **kwargs)

    monkeypatch.setattr(recognition, "run_worker", record)
    assert recognition.recognize_pdf(source, profile, store=root) == original
    assert calls == [entry.key.page_number]
    assert len(store.entries()) == 5  # three original pages, planted entry, replacement


def test_group_writable_store_rejected(source, tmp_path):
    from iceshelf_capture.errors import CaptureError

    root = tmp_path / "store"
    root.mkdir()
    root.chmod(0o770)
    profile = RecognitionProfile(name="cache", revision=1, ocr=OCRRules(languages=("deu",)))
    with pytest.raises(CaptureError, match="owned by the current user.*group/world-writable"):
        recognition.recognize_pdf(source, profile, store=root)


@pytest.mark.parametrize("name", ["field", "x" * 257])
def test_zone_bound_keeps_whole_lines(monkeypatch, name):
    from PIL import Image
    from pydantic import ValidationError

    from iceshelf_capture import native_ocr
    from iceshelf_capture.geometry import RasterGeometry
    from iceshelf_capture.models_observation import Engine, ProfileRef
    from iceshelf_capture.native_tesseract import Line

    class Stub:
        engine = Engine(name="test", version="1")

        def __init__(self, *args):
            pass

        def close(self):
            pass

        def read(self, *args, **kwargs):
            return [Line("abcd", (1, 1, 5, 5), 1), Line("efgh", (1, 6, 5, 9), 1)], ()

    monkeypatch.setattr(native_ocr, "MAX_PAGE_TEXT", 7)
    profile = RecognitionProfile(name="zone", revision=1, ocr=OCRRules(languages=("deu",)))
    context = SimpleNamespace(
        profile=profile,
        profile_ref=ProfileRef(name="zone", revision=1),
        page_id="page",
        source_sha256="a" * 64,
    )
    geometry = RasterGeometry(
        media_box=(0, 0, 72, 72),
        crop_box=(0, 0, 72, 72),
        rotation_clockwise=0,
        dpi=72,
        width_px=72,
        height_px=72,
    )
    with pytest.raises(ValidationError) if len(name) > 256 else nullcontext():
        result = native_ocr.read_zone(
            Image.new("L", (72, 72)),
            geometry,
            context,
            ((0, 0), (72, 0), (72, 72), (0, 72)),
            name,
            Stub(),
        )
        assert result.value == "abcd"
        assert "OCR zone text bound exceeded" in result.review
