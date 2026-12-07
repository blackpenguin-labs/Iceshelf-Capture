"""Recognition plumbing: profiles, job planning, the recognize operation, and result binding."""

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from corpus.testpack import build
from iceshelf_capture import recognition
from iceshelf_capture.cli import app
from iceshelf_capture.errors import CaptureError, IsolationError
from iceshelf_capture.models import SourcePage
from iceshelf_capture.models_observation import Engine, Observation, ObservationSet, ProfileRef
from iceshelf_capture.models_recognition import (
    MAX_PROFILE_BYTES,
    RecognitionProfile,
    load_profile,
    profile_digest,
)
from iceshelf_capture.worker_protocol import WorkerRequest

CODES = {"name": "codes", "revision": 1, "codes": {"symbologies": ["QRCode"]}}


def _profile(**changes) -> RecognitionProfile:
    return RecognitionProfile.model_validate_json(json.dumps({**CODES, **changes}))


@pytest.fixture
def pack(tmp_path: Path) -> Path:
    path = tmp_path / "pack.pdf"
    path.write_bytes(build()[0])
    return path


def test_profile_needs_work_and_consistent_anchors():
    with pytest.raises(ValidationError):
        _profile(codes=None)
    zones = {
        "page_size": [595.0, 842.0],
        "anchors": [
            {"name": "a", "kind": "text", "position": [10.0, 10.0]},
            {"name": "b", "kind": "mark", "position": [500.0, 800.0]},
        ],
        "zones": [{"name": "z", "box": [0.0, 0.0, 10.0, 10.0]}],
    }
    with pytest.raises(ValidationError, match="Text anchors"):
        _profile(zones=zones)
    zones["anchors"][0]["text"] = "Rechnung"
    assert _profile(zones=zones).zones is not None
    with pytest.raises(ValidationError):
        _profile(dpi=301.0)


def test_profile_loading_is_bounded_and_strict(tmp_path: Path):
    path = tmp_path / "profile.json"
    path.write_text(json.dumps(CODES))
    assert load_profile(path).name == "codes"
    path.write_text(json.dumps({**CODES, "extra": 1}))
    with pytest.raises(CaptureError, match="recognition-profile/1"):
        load_profile(path)
    path.write_bytes(b" " * (MAX_PROFILE_BYTES + 1))
    with pytest.raises(CaptureError, match="1 MiB"):
        load_profile(path)
    assert profile_digest(_profile()) != profile_digest(_profile(revision=2))


def _pages(count: int, size: float = 595.0) -> tuple[SourcePage, ...]:
    return tuple(
        SourcePage(
            page_id=f"p{n}", page_number=n, media_box=(0.0, 0.0, size, size), rotation_clockwise=0
        )
        for n in range(1, count + 1)
    )


def test_jobs_respect_page_and_pixel_budgets():
    jobs = recognition.plan_jobs(_pages(60), 200.0)
    assert [len(job) for job in jobs] == [25, 25, 10]
    assert [n for job in jobs for n in job] == list(range(1, 61))
    # 4000 pt at 300 DPI is about 16667 px per side: 278 Mpx, so one page per job.
    assert recognition.plan_jobs(_pages(3, 4000.0), 300.0) == ((1,), (2,), (3,))


@pytest.mark.parametrize(
    "fields",
    [
        {"operation": "recognize"},
        {"operation": "recognize", "pages": [1]},
        {"operation": "recognize", "profile": CODES, "pages": [2, 1]},
        {"operation": "recognize", "profile": CODES, "pages": [1, 1]},
        {"operation": "inventory", "profile": CODES},
        {"operation": "inventory", "pages": [1]},
    ],
)
def test_recognize_request_is_strict(fields):
    with pytest.raises(ValidationError):
        WorkerRequest.model_validate_json(json.dumps({"input_path": "/in.pdf", **fields}))


def test_recognize_binds_source_pages_and_profile(pack: Path):
    profile = _profile()
    result = recognition.recognize_pdf(pack, profile)
    assert result.pages == (1, 2, 3, 4, 5, 6)
    assert result.profile == ProfileRef(name="codes", revision=1)
    assert result.profile_sha256 == profile_digest(profile)


def test_recognize_rejects_foreign_observations():
    digest = "a" * 64
    ref = ProfileRef(name="codes", revision=1)
    foreign = Observation(
        kind="code",
        source_page_id=f"sha256:{digest}:page:9",
        source_sha256=digest,
        engine=Engine(name="zxing-cpp", version="3"),
        profile=ref,
        value="x",
    )
    result = ObservationSet(
        operation="recognize",
        source_sha256=digest,
        profile=ref,
        profile_sha256="b" * 64,
        pages=(1,),
        observations=(foreign,),
    )
    with pytest.raises(IsolationError, match="WORKER_PROTOCOL"):
        recognition._check(result, digest, (1,), ref, "b" * 64)
    clean = result.model_copy(update={"observations": ()})
    recognition._check(clean, digest, (1,), ref, "b" * 64)
    with pytest.raises(IsolationError):
        recognition._check(clean, digest, (1,), ref, "c" * 64)


def test_cli_writes_a_new_observation_set(pack: Path, tmp_path: Path):
    from typer.testing import CliRunner

    profile = tmp_path / "profile.json"
    profile.write_text(json.dumps(CODES))
    output = tmp_path / "observations.json"
    args = ["recognize", str(pack), "--profile", str(profile), "--output", str(output)]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    stored = ObservationSet.model_validate_json(output.read_bytes())
    assert stored.pages == (1, 2, 3, 4, 5, 6)
    again = CliRunner().invoke(app, args)
    assert again.exit_code == 1
    assert ObservationSet.model_validate_json(output.read_bytes()) == stored
