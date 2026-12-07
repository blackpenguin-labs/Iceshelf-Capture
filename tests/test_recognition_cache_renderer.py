"""Renderer provenance participates in recognition cache identity."""

import json
import subprocess
import sys

import pikepdf
import pytest
from typer.testing import CliRunner

from iceshelf_capture import recognition
from iceshelf_capture.artifact_store import ArtifactKey, ArtifactStore
from iceshelf_capture.cli import app
from iceshelf_capture.journal import writer_lock
from iceshelf_capture.models_observation import Engine
from iceshelf_capture.models_recognition import OCRRules, RecognitionProfile, profile_digest
from iceshelf_capture.publication import canonical_json, sha256
from iceshelf_capture.recognition_cache import artifact_key
from tests.test_status import started


@pytest.fixture
def inputs(tmp_path):
    path = tmp_path / "pages.pdf"
    with pikepdf.Pdf.new() as pdf:
        pdf.add_blank_page()
        pdf.add_blank_page()
        pdf.save(path)
    profile = RecognitionProfile(name="test", revision=1, ocr=OCRRules(languages=("eng",)))
    return path, tmp_path / "store", profile


def track(monkeypatch, renderer, *, change_ocr=False):
    run = recognition.run_worker
    calls = []
    engines_seen = []

    def wrapped(request, **kwargs):
        if request.operation == "recognize":
            calls.extend(request.pages)
        response = run(request, **kwargs)
        if request.operation == "ocr_info":
            engines = response.result
            ocr = (
                engines.ocr.model_copy(update={"version": "changed"}) if change_ocr else engines.ocr
            )
            engines = engines.model_copy(update={"ocr": ocr, "renderer": renderer})
            engines_seen.append(engines)
            return response.model_copy(update={"result": engines})
        if request.operation == "recognize" and change_ocr:
            result = response.result
            observations = tuple(
                o.model_copy(update={"engine": o.engine.model_copy(update={"version": "changed"})})
                if o.engine.name == "tesseract"
                else o
                for o in result.observations
            )
            return response.model_copy(
                update={"result": result.model_copy(update={"observations": observations})}
            )
        return response

    monkeypatch.setattr(recognition, "run_worker", wrapped)
    return calls, engines_seen


RENDERER = Engine(name="pdfium", version="156", parameters={"flags": "A", "origin": "B"})


def variant(field):
    if field == "version":
        return RENDERER.model_copy(update={"version": "159"})
    return RENDERER.model_copy(update={"parameters": {**RENDERER.parameters, field: "changed"}})


@pytest.mark.tessdata
def test_same_renderer_reuses_all_pages(inputs, monkeypatch):
    source, store, profile = inputs
    calls, _ = track(monkeypatch, RENDERER)
    first = recognition.recognize_pdf(source, profile, store=store)
    assert calls == [1, 2]
    calls.clear()
    assert recognition.recognize_pdf(source, profile, store=store) == first
    assert calls == []


@pytest.mark.tessdata
@pytest.mark.parametrize("field", ["version", "flags", "origin", "ocr"])
def test_changed_engine_misses_and_preserves_entries(inputs, monkeypatch, field):
    source, store, profile = inputs
    with monkeypatch.context() as patch:
        track(patch, RENDERER)
        recognition.recognize_pdf(source, profile, store=store)
    artifacts = ArtifactStore(store)
    before = artifacts.entries()
    assert len(before) == 2
    calls, _ = track(
        monkeypatch, RENDERER if field == "ocr" else variant(field), change_ocr=field == "ocr"
    )
    result = recognition.recognize_pdf(source, profile, store=store)
    assert calls == [1, 2]
    after = artifacts.entries()
    assert after[:2] == before and len(after) == 4
    assert all(artifacts.lookup(entry.key) == entry.sha256 for entry in after)
    calls.clear()
    assert recognition.recognize_pdf(source, profile, store=store) == result
    assert calls == []


@pytest.mark.tessdata
def test_legacy_key_misses_and_status_remains_valid(inputs, monkeypatch):
    source, store, profile = inputs
    calls, seen = track(monkeypatch, RENDERER)
    first = recognition.recognize_pdf(source, profile)
    engine = seen[-1].ocr
    page = first.model_copy(
        update={
            "pages": (1,),
            "observations": tuple(
                o for o in first.observations if o.source_page_id.endswith(":page:1")
            ),
        }
    )
    key = ArtifactKey(
        input_sha256=sha256(source.read_bytes()),
        page_number=1,
        operation="recognize-ocr/1",
        engine_version=engine.version,
        params_digest=sha256(
            canonical_json(
                {
                    "profile": profile_digest(profile),
                    "engine": engine.model_dump(mode="json"),
                    "implementation": "ocr-geometry/4",
                }
            )
        ),
    )
    store.mkdir(mode=0o700)
    started(store)
    artifacts = ArtifactStore(store)
    with writer_lock(store):
        blob = artifacts.put(page.model_dump_json().encode())
        artifacts.append(key, blob)
    legacy = artifacts.entries()[0]
    calls.clear()
    assert recognition.recognize_pdf(source, profile, store=store) == first
    assert calls == [1, 2]
    entries = artifacts.entries()
    assert len(entries) == 3 and entries[0] == legacy
    assert artifacts.lookup(key) == blob
    status = CliRunner().invoke(app, ["status", str(store), "--json"])
    assert status.exit_code == 3, status.output
    report = json.loads(status.stdout)
    assert report["schema_version"] == "status/1"
    assert report["state"] == "resumable" and report["reason"] is None
    assert report["artifact_index_entries"] == 3
    assert report["artifact_missing"] == []
    assert artifacts.inspect() == (3, ())


def test_parent_imports_no_native_libraries():
    process = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import iceshelf_capture.recognition; "
            "import iceshelf_capture.recognition_cache; "
            "assert not any(x in sys.modules for x in ('pypdfium2', 'pikepdf'))",
        ],
        capture_output=True,
        text=True,
    )
    assert process.returncode == 0, process.stderr


@pytest.mark.parametrize("field", ["version", "flags", "origin"])
def test_key_binds_renderer(field):
    profile = RecognitionProfile(name="test", revision=1, ocr=OCRRules(languages=("eng",)))
    engine = Engine(name="tesseract", version="5")
    key = artifact_key("a" * 64, 1, profile, engine, RENDERER)
    assert key == artifact_key("a" * 64, 1, profile, engine, RENDERER.model_copy(deep=True))
    assert key != artifact_key("a" * 64, 1, profile, engine, variant(field))
    assert key.operation == "recognize-ocr/1" and key.engine_version == "5"
