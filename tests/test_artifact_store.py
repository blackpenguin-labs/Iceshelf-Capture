import hashlib

import pytest

from iceshelf_capture import artifact_store
from iceshelf_capture.artifact_store import ArtifactKey, ArtifactStore
from iceshelf_capture.errors import CaptureError


def key():
    return ArtifactKey(
        input_sha256="a" * 64,
        page_number=1,
        operation="ocr",
        engine_version="test/1",
        params_digest="b" * 64,
    )


def test_store_roundtrip_write_once_and_latest(tmp_path):
    store = ArtifactStore(tmp_path)
    assert not store.path.exists()
    assert store.lookup(key()) is None
    digest = store.put(b"observation")
    assert digest == hashlib.sha256(b"observation").hexdigest()
    before = (store.path / digest).stat()
    assert store.put(b"observation") == digest
    assert (store.path / digest).stat().st_ino == before.st_ino
    assert store.get(digest) == b"observation"
    store.append(key(), digest)
    assert store.lookup(key()) == digest
    other = store.put(b"new observation")
    store.append(key(), other)
    assert store.lookup(key()) == other
    (store.path / other).unlink()
    assert store.lookup(key()) is None  # No fallback to an older observation.
    assert store.inspect() == (2, (other,))


def test_tamper_is_never_overwritten(tmp_path):
    store = ArtifactStore(tmp_path)
    digest = store.put(b"original")
    store.append(key(), digest)
    (store.path / digest).write_bytes(b"tampered")
    with pytest.raises(CaptureError, match="hash mismatch"):
        store.get(digest)
    with pytest.raises(CaptureError):
        store.put(b"original")
    assert (store.path / digest).read_bytes() == b"tampered"
    assert store.lookup(key()) is None
    assert store.inspect() == (1, (digest,))


def test_size_limits(tmp_path, monkeypatch):
    store = ArtifactStore(tmp_path)
    monkeypatch.setattr(artifact_store, "MAX_BLOB_BYTES", 3)
    with pytest.raises(CaptureError, match="256 MiB"):
        store.put(b"four")
    digest = store.put(b"abc")
    monkeypatch.setattr(artifact_store, "MAX_BLOB_BYTES", 2)
    with pytest.raises(CaptureError, match="limit"):
        store.get(digest)
    monkeypatch.setattr(artifact_store, "MAX_BLOB_BYTES", 3)
    monkeypatch.setattr(artifact_store, "MAX_INDEX_BYTES", 10)
    with pytest.raises(CaptureError, match="4 MiB"):
        store.append(key(), digest)
    (store.path / "index.jsonl").write_bytes(b"x" * 11)
    with pytest.raises(CaptureError, match="limit"):
        store.entries()


@pytest.mark.parametrize("data", [b"{}\n", b"not json\n", b"\n"])
def test_corrupt_index(tmp_path, data):
    store = ArtifactStore(tmp_path)
    store.put(b"a")
    (store.path / "index.jsonl").write_bytes(data)
    with pytest.raises(CaptureError, match="index"):
        store.entries()


def test_symlinks_and_invalid_digest(tmp_path):
    store = ArtifactStore(tmp_path)
    digest = store.put(b"blob")
    target = tmp_path / "target"
    target.write_bytes(b"blob")
    (store.path / digest).unlink()
    (store.path / digest).symlink_to(target)
    with pytest.raises(CaptureError):
        store.get(digest)
    with pytest.raises(CaptureError):
        store.put(b"blob")
    with pytest.raises(CaptureError):
        store.get("../target")
    assert target.read_bytes() == b"blob"
