"""Evidence stays valid when PDFium is not the default pdfium-binaries build (#185).

pypdfium2 names a non-default binary in its version string, for example
``159.0.8149.0@sourcebuild-toolchained`` or ``...:V8,XFA``; the 5.15 wheels ship such a binary.
``@`` and ``,`` are outside ``Engine.version``, so the worker answered ``WORKER_CRASH`` for ink
and text-layer zone evidence. The native readers run in this process here, so the reported build
can be replaced; the strict worker path itself is covered by ``test_blank_pages`` and
``test_zones``.
"""

from pathlib import Path
from types import SimpleNamespace

import pikepdf
import pypdfium2 as pdfium
import pytest

from corpus.testpack import build
from iceshelf_capture import native_ink, native_recognition
from iceshelf_capture.models_observation import Engine
from iceshelf_capture.models_recognition import load_profile
from iceshelf_capture.native_raster import pdfium_build, pdfium_engine
from iceshelf_capture.worker_protocol import WorkerRequest

PROFILE_PATH = Path(__file__).resolve().parents[1] / "corpus" / "profiles" / "testpack-form.json"
FORM = 4


def _info(**changes) -> SimpleNamespace:
    """The fields of pypdfium2's ``PDFIUM_INFO`` that the version string is built from."""
    fields = {
        "api_tag": (159, 0, 8149, 0),
        "n_commits": 0,
        "hash": None,
        "flags": (),
        "origin": "pdfium-binaries",
    }
    return SimpleNamespace(**{**fields, **changes})


SOURCE_BUILD = _info(origin="sourcebuild-toolchained")


@pytest.mark.parametrize(
    "info,version,build",
    [
        (_info(), "159.0.8149.0", {}),
        (SOURCE_BUILD, "159.0.8149.0", {"origin": "sourcebuild-toolchained"}),
        (_info(flags=("V8", "XFA")), "159.0.8149.0", {"flags": "V8,XFA"}),
        # One flag alone was a valid version before (``159.0.8149.0:V8``); it moves as well.
        (_info(flags=("V8",)), "159.0.8149.0", {"flags": "V8"}),
        (
            _info(n_commits=3, hash="g1a2b3c4", origin="system", flags=("V8",)),
            "159.0.8149.0+3.g1a2b3c4",
            {"flags": "V8", "origin": "system"},
        ),
    ],
)
def test_every_build_yields_a_valid_engine(info, version, build):
    assert pdfium_build(info) == (version, build)
    Engine(name="pdfium", version=version, parameters=build)


def test_the_default_build_keeps_the_previous_engine_identity(monkeypatch):
    """Stored evidence and cache keys of a pdfium-binaries build without flags do not change."""
    monkeypatch.setattr(pdfium.version, "PDFIUM_INFO", _info())
    assert pdfium_engine() == Engine(name="pdfium", version="159.0.8149.0")
    assert pdfium_engine("zone-text", {"zone": "total"}) == Engine(
        name="zone-text", version="159.0.8149.0", parameters={"zone": "total"}
    )


def test_the_installed_build_is_reported_by_its_numeric_version():
    info = pdfium.version.PDFIUM_INFO
    assert pdfium_engine().version.startswith(".".join(str(part) for part in info.api_tag))


def test_ink_evidence_names_a_non_default_build(tmp_path, monkeypatch):
    monkeypatch.setattr(pdfium.version, "PDFIUM_INFO", SOURCE_BUILD)
    path = tmp_path / "blank.pdf"
    with pikepdf.Pdf.new() as pdf:
        pdf.add_blank_page(page_size=(300, 400))
        pdf.save(path)
    result = native_ink.measure(
        WorkerRequest(operation="page_ink", input_path=str(path), pages=(1,))
    )
    assert result.engine == Engine(
        name="pdfium", version="159.0.8149.0", parameters={"origin": "sourcebuild-toolchained"}
    )
    assert result.pages[0].ink_share == 0.0


def test_text_layer_zones_name_a_non_default_build(tmp_path, monkeypatch):
    monkeypatch.setattr(pdfium.version, "PDFIUM_INFO", SOURCE_BUILD)
    data, labels = build()
    path = tmp_path / "testpack.pdf"
    path.write_bytes(data)
    result = native_recognition.recognize(
        WorkerRequest(
            operation="recognize",
            input_path=str(path),
            profile=load_profile(PROFILE_PATH),
            pages=(FORM,),
        )
    )
    zones = [item for item in result.observations if item.kind == "zone_text"]
    assert {item.engine.parameters["zone"] for item in zones} == {
        zone.name for zone in labels.sheets[FORM - 1].zones
    }
    for item in zones:
        assert item.engine.name == "zone-text"
        assert item.engine.version == "159.0.8149.0"
        assert item.engine.parameters["origin"] == "sourcebuild-toolchained"
