"""A damaged blob costs a recomputation, never the recognition result (#64).

The store reads a blob whose bytes no longer match its digest as a cache miss and never
overwrites it (tests/test_artifact_store.py). Recognition is deterministic, so the recomputed
page hashes to the name of the damaged file: the page stays uncached, and the run still returns
its result. Once the blob is removed, the page is cached again.
"""

import re

import pytest
from PIL import Image, ImageDraw

from iceshelf_capture import artifact_store
from iceshelf_capture.artifact_store import ArtifactStore
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.models_recognition import OCRRules, RecognitionProfile
from iceshelf_capture.recognition import recognize_pdf

pytestmark = pytest.mark.tessdata

BLOB_NAME = re.compile(r"[0-9a-f]{64}")


def _fixture(tmp_path):
    page = Image.new("L", (1654, 2339), 255)
    ImageDraw.Draw(page).rectangle((200, 200, 900, 260), fill=0)
    source = tmp_path / "scan.pdf"
    page.save(source, format="PDF", resolution=200)
    profile = RecognitionProfile(name="ocr-only", revision=1, ocr=OCRRules(languages=("deu",)))
    return source, profile


def _damage_every_blob(store_root):
    blobs = [p for p in ArtifactStore(store_root).path.iterdir() if BLOB_NAME.fullmatch(p.name)]
    assert blobs, "the first run cached nothing"
    for blob in blobs:
        data = bytearray(blob.read_bytes())
        data[len(data) // 2] ^= 0x01
        blob.write_bytes(bytes(data))
    return [blob.name for blob in blobs]


def test_control_a_damaged_blob_is_reported_by_the_store(tmp_path):
    source, profile = _fixture(tmp_path)
    store = tmp_path / "store"
    recognize_pdf(source, profile, store=store)
    damaged = _damage_every_blob(store)
    assert sorted(ArtifactStore(store).inspect()[1]) == sorted(damaged)


def test_recognition_still_returns_its_result_after_a_blob_was_damaged(tmp_path):
    source, profile = _fixture(tmp_path)
    store = tmp_path / "store"
    reference = recognize_pdf(source, profile)  # no store
    recognize_pdf(source, profile, store=store)
    _damage_every_blob(store)
    try:
        again = recognize_pdf(source, profile, store=store)
    except CaptureError as error:
        pytest.fail(
            f"store-backed recognition failed after one blob was damaged: {error.code}: {error}"
        )
    assert again.model_dump_json() == reference.model_dump_json()


def test_recognition_still_returns_its_result_after_a_blob_outgrew_the_limit(tmp_path, monkeypatch):
    source, profile = _fixture(tmp_path)
    store = tmp_path / "store"
    reference = recognize_pdf(source, profile, store=store)
    blobs = [p for p in ArtifactStore(store).path.iterdir() if BLOB_NAME.fullmatch(p.name)]
    limit = max(blob.stat().st_size for blob in blobs)
    monkeypatch.setattr(artifact_store, "MAX_BLOB_BYTES", limit)
    for blob in blobs:
        blob.write_bytes(blob.read_bytes().ljust(limit + 1))
    again = recognize_pdf(source, profile, store=store)
    assert again.model_dump_json() == reference.model_dump_json()
    assert sorted(ArtifactStore(store).inspect()[1]) == sorted(blob.name for blob in blobs)


def test_a_removed_damaged_blob_is_cached_again(tmp_path):
    source, profile = _fixture(tmp_path)
    store = tmp_path / "store"
    recognize_pdf(source, profile, store=store)
    damaged = _damage_every_blob(store)
    for name in damaged:
        (ArtifactStore(store).path / name).unlink()
    recognize_pdf(source, profile, store=store)
    assert ArtifactStore(store).inspect()[1] == ()
    assert all(ArtifactStore(store).get(name) for name in damaged)


def test_any_other_store_failure_is_still_raised(tmp_path, monkeypatch):
    source, profile = _fixture(tmp_path)

    def refuse(self, data):
        raise CaptureError("Artifact read-back hash mismatch.")

    monkeypatch.setattr(ArtifactStore, "put", refuse)
    with pytest.raises(CaptureError, match="read-back"):
        recognize_pdf(source, profile, store=tmp_path / "store")
