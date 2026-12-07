"""Review follow-ups for #8: bounded observations, explicit reader options, safe CLI errors."""

import json
from pathlib import Path
from types import SimpleNamespace

import pikepdf
import pytest
from PIL import Image
from typer.testing import CliRunner

from corpus.testpack import SEPARATOR_VALUE
from iceshelf_capture import native_codes, publication
from iceshelf_capture.cli import app
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.geometry import RasterGeometry
from iceshelf_capture.models_observation import Engine, Observation, ObservationSet, ProfileRef
from iceshelf_capture.models_recognition import CodeRules, RecognitionProfile, profile_digest
from iceshelf_capture.proposals import propose
from iceshelf_capture.publication import sha256
from iceshelf_capture.recognition_context import PageContext

GEOMETRY = RasterGeometry(
    media_box=(0.0, 0.0, 200.0, 300.0),
    crop_box=(0.0, 0.0, 200.0, 300.0),
    rotation_clockwise=0,
    dpi=72.0,
    width_px=200,
    height_px=300,
)


def _profile(name="separators", payloads=(SEPARATOR_VALUE,)) -> RecognitionProfile:
    return RecognitionProfile(
        name=name,
        revision=1,
        codes=CodeRules(symbologies=("QRCode",), separator_values=payloads),
    )


def _result(valid: bool, n: int):
    point = SimpleNamespace(x=float(n % 100), y=float(n % 150))
    return SimpleNamespace(
        format=native_codes.zxingcpp.BarcodeFormat.QRCode,
        valid=valid,
        text=f"V{n}" if valid else "",
        error=None if valid else SimpleNamespace(type=SimpleNamespace(name="Checksum")),
        position=SimpleNamespace(
            top_left=point, top_right=point, bottom_right=point, bottom_left=point
        ),
    )


def test_candidates_are_capped_valid_first_and_options_are_explicit(monkeypatch):
    calls = []

    def reader(image, **options):
        calls.append(options)
        return [_result(False, n) for n in range(80)] + [_result(True, n) for n in range(5)]

    monkeypatch.setattr(native_codes.zxingcpp, "read_barcodes", reader)
    profile = _profile()
    context = PageContext(
        page_number=1,
        page_id="sha256:" + "a" * 64 + ":page:1",
        source_sha256="a" * 64,
        profile=profile,
        profile_ref=ProfileRef(name=profile.name, revision=1),
    )
    found = native_codes.detect_codes(Image.new("L", (200, 300), 255), GEOMETRY, context)
    assert len(found) == native_codes.MAX_CODES_PER_PAGE
    assert [item.value for item in found[:5]] == ["V0", "V1", "V2", "V3", "V4"]
    assert native_codes.TRUNCATED in found[-1].review
    assert not any(native_codes.TRUNCATED in item.review for item in found[:-1])
    options = {key: value for key, value in calls[0].items() if key.startswith("try_")}
    recorded = found[0].engine.parameters
    assert options == native_codes.READER_OPTIONS
    assert all(recorded[key] == str(value).lower() for key, value in options.items())


def _pdf(tmp_path: Path) -> Path:
    path = tmp_path / "input.pdf"
    with pikepdf.Pdf.new() as document:
        document.add_blank_page(page_size=(200, 300))
        document.add_blank_page(page_size=(200, 300))
        document.save(path)
    return path


def _observations(path: Path, profile: RecognitionProfile, value: str) -> ObservationSet:
    digest = sha256(path.read_bytes())
    ref = ProfileRef(name=profile.name, revision=profile.revision)
    item = Observation(
        kind="code",
        source_page_id=f"sha256:{digest}:page:1",
        source_sha256=digest,
        profile=ref,
        engine=Engine(name="synthetic", version="1"),
        value=value,
        symbology="QRCode",
    )
    return ObservationSet(
        operation="recognize",
        source_sha256=digest,
        profile=ref,
        profile_sha256=profile_digest(profile),
        pages=(1, 2),
        observations=(item,),
    )


def _args(tmp_path, path, profile, obs, output, layout):
    obs_path, profile_path = tmp_path / "obs.json", tmp_path / "profile.json"
    obs_path.write_text(obs if isinstance(obs, str) else obs.model_dump_json())
    profile_path.write_text(profile.model_dump_json())
    return [
        "propose",
        str(path),
        "--observations",
        str(obs_path),
        "--profile",
        str(profile_path),
        "--output",
        str(output),
        "--layout",
        str(layout),
    ]


def test_invalid_observation_files_never_echo_payloads(tmp_path):
    path, profile = _pdf(tmp_path), _profile()
    data = json.loads(_observations(path, profile, SEPARATOR_VALUE).model_dump_json())
    secret = "PRIVATE-PAYLOAD-" + "x" * 70000
    data["observations"][0]["value"] = secret
    args = _args(
        tmp_path, path, profile, json.dumps(data), tmp_path / "p.json", tmp_path / "l.json"
    )
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 1
    assert "PRIVATE-PAYLOAD" not in result.output
    assert "observation-set/1" in result.output


def test_aliased_output_paths_publish_nothing(tmp_path):
    path, profile = _pdf(tmp_path), _profile()
    obs = _observations(path, profile, SEPARATOR_VALUE)
    output = tmp_path / "a.json"
    args = _args(tmp_path, path, profile, obs, output, tmp_path / "." / "sub" / ".." / "a.json")
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 1
    assert not output.exists()


def test_failed_layout_write_removes_the_new_proposal(tmp_path, monkeypatch):
    path, profile = _pdf(tmp_path), _profile()
    obs = _observations(path, profile, SEPARATOR_VALUE)
    output, layout = tmp_path / "proposal.json", tmp_path / "layout.json"
    original = publication.write_new_json

    def failing(target, value):
        if target == layout:
            raise OSError("disk full")
        original(target, value)

    monkeypatch.setattr("iceshelf_capture.cli_proposals.write_new_json", failing)
    result = CliRunner().invoke(app, _args(tmp_path, path, profile, obs, output, layout))
    assert result.exit_code == 1
    assert not output.exists() and not layout.exists()


def test_overlong_exclusion_reason_is_a_fixed_error(tmp_path):
    payload = "P" * 256
    profile = RecognitionProfile(
        name="n" * 128,
        revision=10**13,
        codes=CodeRules(symbologies=("QRCode",), separator_values=(payload,)),
    )
    path = _pdf(tmp_path)
    with pytest.raises(CaptureError) as error:
        propose([path], [_observations(path, profile, payload)], profile)
    assert payload not in str(error.value)
