"""Recognition cache index hard-link and torn-tail integrity."""

import os
from pathlib import Path

import pytest

from iceshelf_capture.artifact_store import ArtifactStore
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.models_recognition import OCRRules, RecognitionProfile
from iceshelf_capture.recognition import recognize_pdf


def synthetic_pdf() -> bytes:
    objects = (
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 72 72] /Resources << >> >>",
    )
    pdf = b"%PDF-1.4\r"
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf += f"{number} 0 obj\r".encode() + body + b"\rendobj\r"
    xref = len(pdf)
    pdf += b"xref\r0 4\r0000000000 65535 f \r"
    pdf += b"".join(f"{offset:010d} 00000 n \r".encode() for offset in offsets)
    pdf += f"trailer\r<< /Size 4 /Root 1 0 R >>\rstartxref\r{xref}\r%%EOF\r".encode()
    assert b"\n" not in pdf
    return pdf


@pytest.fixture
def setup_cache(tmp_path: Path):
    source = tmp_path / "original.pdf"
    source.write_bytes(synthetic_pdf())
    root = tmp_path / "store"
    artifacts = root / ".spcap" / "artifacts"
    artifacts.mkdir(parents=True, mode=0o700)
    root.chmod(0o700)
    (root / ".spcap").chmod(0o700)
    profile = RecognitionProfile(name="test", revision=1, ocr=OCRRules(languages=("eng",)))
    return source, root, artifacts / "index.jsonl", profile


def test_hardlinked_pdf_index_rejected(setup_cache):
    source, root, index, profile = setup_cache
    before = source.read_bytes()
    os.link(source, index)
    error = None
    try:
        recognize_pdf(source, profile, store=root)
    except CaptureError as exc:
        error = exc
    assert source.read_bytes() == before
    assert index.read_bytes() == before
    assert error is not None and "Artifact index" in str(error)


def test_unaliased_index_control(setup_cache):
    source, root, index, profile = setup_cache
    before = source.read_bytes()
    index.write_bytes(b"")
    result = recognize_pdf(source, profile, store=root)
    assert result.pages == (1,)
    assert source.read_bytes() == before
    assert len(ArtifactStore(root).entries()) == 1


def test_unaliased_torn_tail_recovers(setup_cache):
    source, root, index, profile = setup_cache
    index.write_bytes(b'{"partial":')
    before = source.read_bytes()
    result = recognize_pdf(source, profile, store=root)
    assert result.pages == (1,)
    assert source.read_bytes() == before
    assert index.read_bytes().endswith(b"\n")
    assert len(ArtifactStore(root).entries()) == 1
