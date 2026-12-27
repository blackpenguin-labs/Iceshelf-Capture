"""The recognition store reuses code observations from another zxing-cpp.

The store key (src/iceshelf_capture/recognition_cache.py:11-27) binds the profile, the OCR
engine and the renderer, but not the code reader version, and adoption
(src/iceshelf_capture/recognition.py:216-223) only checks the OCR engine. A cached page whose
code observation was written by a different zxing-cpp version is adopted as is, so the result
reports a reader version that did not produce it and a reader upgrade never takes effect.
"""

import json
from importlib.metadata import version

import pytest
import zxingcpp
from PIL import Image

from iceshelf_capture import recognition_cache
from iceshelf_capture.artifact_store import ArtifactStore
from iceshelf_capture.journal import writer_lock
from iceshelf_capture.models_recognition import CodeRules, OCRRules, RecognitionProfile
from iceshelf_capture.recognition import recognize_pdf

pytestmark = pytest.mark.tessdata

OLDER = "3.0.0-older"


def _fixture(tmp_path):
    code = zxingcpp.write_barcode_to_image(
        zxingcpp.create_barcode("SAMPLE-QR", zxingcpp.BarcodeFormat.QRCode), scale=12
    )
    view = memoryview(code)
    page = Image.new("L", (1654, 2339), 255)
    page.paste(Image.frombytes("L", (view.shape[1], view.shape[0]), bytes(view)), (200, 200))
    source = tmp_path / "qr.pdf"
    page.save(source, format="PDF", resolution=200)
    profile = RecognitionProfile(
        name="codes-ocr",
        revision=1,
        ocr=OCRRules(languages=("deu",)),
        codes=CodeRules(symbologies=("QRCode",)),
    )
    return source, profile


def _reader_versions(observations):
    return {o.engine.version for o in observations.observations if o.kind == "code"}


def _pretend_older_reader(store_root):
    """Rewrite every cached page so its code observations name another reader version."""
    cache = ArtifactStore(store_root)
    with writer_lock(store_root):
        for entry in cache.entries():
            blob = json.loads(cache.get(entry.sha256))
            for observation in blob["observations"]:
                if observation["kind"] == "code":
                    observation["engine"]["version"] = OLDER
            cache.append(entry.key, cache.put(json.dumps(blob).encode()))


def test_control_a_fresh_run_reports_the_installed_reader(tmp_path):
    source, profile = _fixture(tmp_path)
    first = recognize_pdf(source, profile, store=tmp_path / "store")
    assert _reader_versions(first) == {version("zxing-cpp")}


def test_a_cache_entry_from_another_reader_version_is_not_adopted(tmp_path):
    source, profile = _fixture(tmp_path)
    store = tmp_path / "store"
    recognize_pdf(source, profile, store=store)
    _pretend_older_reader(store)
    second = recognize_pdf(source, profile, store=store)
    assert _reader_versions(second) == {version("zxing-cpp")}, (
        f"second run adopted a stale entry: code observations report reader versions "
        f"{sorted(_reader_versions(second))}, installed is {version('zxing-cpp')}"
    )


def _entries(store_root):
    return len(ArtifactStore(store_root).entries())


def test_the_key_names_the_code_reader(tmp_path, monkeypatch):
    """A page without any code leaves no reader version in its blob, so the key must differ."""
    source, profile = _fixture(tmp_path)
    store = tmp_path / "store"
    recognize_pdf(source, profile, store=store)
    recognize_pdf(source, profile, store=store)
    assert _entries(store) == 1
    monkeypatch.setattr(recognition_cache, "version", lambda _name: OLDER)
    recognize_pdf(source, profile, store=store)
    assert _entries(store) == 2


def test_without_codes_the_reader_does_not_matter(tmp_path, monkeypatch):
    source, profile = _fixture(tmp_path)
    profile = profile.model_copy(update={"codes": None})
    store = tmp_path / "store"
    recognize_pdf(source, profile, store=store)
    monkeypatch.setattr(recognition_cache, "version", lambda _name: OLDER)
    recognize_pdf(source, profile, store=store)
    assert _entries(store) == 1
