"""Hash/profile-bound separator suggestions, review gates, CLI, and plan/3 composition."""

import io
import json
from pathlib import Path

import pikepdf
import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from corpus.testpack import SEPARATOR_VALUE, build
from iceshelf_capture.batch_compose import create_batch_plan
from iceshelf_capture.cli import app
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.models_observation import Engine, Observation, ObservationSet, ProfileRef
from iceshelf_capture.models_proposal import Proposal
from iceshelf_capture.models_recognition import CodeRules, RecognitionProfile, profile_digest
from iceshelf_capture.proposals import propose
from iceshelf_capture.publication import canonical_json, sha256
from iceshelf_capture.recognition import recognize_pdf


@pytest.fixture
def profile():
    return RecognitionProfile(
        name="separators",
        revision=2,
        codes=CodeRules(
            symbologies=("QRCode", "Code128", "DataMatrix"),
            separator_values=(SEPARATOR_VALUE, "OTHER"),
        ),
    )


def pdf(tmp_path, pages):
    path = tmp_path / f"input-{len(list(tmp_path.glob('*.pdf')))}.pdf"
    with pikepdf.Pdf.new() as document:
        for _ in range(pages):
            document.add_blank_page(page_size=(200, 300))
        document.save(path)
    return path


def observations(path, profile, values):
    digest = sha256(path.read_bytes())
    ref = ProfileRef(name=profile.name, revision=profile.revision)
    items = []
    for n, codes in enumerate(values, 1):
        for value in codes:
            symbology = "QRCode"
            if isinstance(value, tuple):
                value, symbology = value
            items.append(
                Observation(
                    kind="code",
                    source_page_id=f"sha256:{digest}:page:{n}",
                    source_sha256=digest,
                    profile=ref,
                    engine=Engine(name="synthetic", version="1"),
                    value=value,
                    symbology=symbology,
                    location=((1.0, 1.0), (2.0, 1.0), (2.0, 2.0), (1.0, 2.0)),
                    review=("unreadable code: Checksum",) if value is None else (),
                )
            )
    return ObservationSet(
        operation="recognize",
        source_sha256=digest,
        profile=ref,
        profile_sha256=profile_digest(profile),
        pages=tuple(range(1, len(values) + 1)),
        observations=tuple(items),
    )


def test_boundaries_exclusions_evidence_and_plan(tmp_path: Path, profile):
    path = pdf(tmp_path, 7)
    obs = observations(
        path, profile, [(SEPARATOR_VALUE,), (), (), (SEPARATOR_VALUE,), (), (), (SEPARATOR_VALUE,)]
    )
    # Supplying the same bytes twice must preserve two input instances.
    result = propose([path, path], [obs, obs], profile)
    assert result.status == "ready" and not result.review
    assert [o.pages for o in result.layout.outputs] == [
        ("1:2", "1:3"),
        ("1:5", "1:6"),
        ("2:2", "2:3"),
        ("2:5", "2:6"),
    ]
    assert [e.page for e in result.layout.exclusions] == ["1:1", "1:4", "1:7", "2:1", "2:4", "2:7"]
    exclusion = next(a for a in result.actions if a.operation == "exclude")
    assert exclusion.evidence[0].value == SEPARATOR_VALUE
    assert "separators" in exclusion.reason and "revision 2" in exclusion.reason
    assert result.inputs[0].observation_sha256 == sha256(
        canonical_json(obs.model_dump(mode="json"))
    )
    plan = create_batch_plan([path, path], result.layout)
    assert plan.schema_version == "plan/3"
    assert len(plan.exclusions) == 6 and len(plan.outputs) == 4
    assert Proposal.model_validate_json(result.model_dump_json()) == result


@pytest.mark.parametrize(
    ("values", "reason"),
    [
        ([(None,), ()], "unreadable_separator_candidate"),
        ([(SEPARATOR_VALUE, None), ()], "unreadable_separator_candidate"),
        ([(SEPARATOR_VALUE, "OTHER"), ()], "conflicting_separators"),
        ([(SEPARATOR_VALUE,), (SEPARATOR_VALUE,), ()], "consecutive_separators"),
        ([(SEPARATOR_VALUE,)], "no_document_pages"),
    ],
)
def test_review_reasons_block_layout(tmp_path, profile, values, reason):
    path = pdf(tmp_path, len(values))
    result = propose([path], [observations(path, profile, values)], profile)
    assert reason in {r.reason for r in result.review}
    assert result.status == "review_required" and result.layout is None


@pytest.fixture
def qr_separators(profile):
    return profile.model_copy(
        update={
            "codes": CodeRules(
                symbologies=profile.codes.symbologies,
                separator_values=profile.codes.separator_values,
                separator_symbologies=("QRCode",),
            )
        }
    )


def test_separator_symbologies_are_an_enabled_subset(profile):
    assert profile.codes.separator_symbologies == ()
    with pytest.raises(ValidationError, match="subset"):
        CodeRules(symbologies=("QRCode",), separator_symbologies=("DataMatrix",))
    assert CodeRules.model_validate_json(
        '{"symbologies":["QRCode","DataMatrix"],"separator_symbologies":["QRCode"]}'
    ).separator_symbologies == ("QRCode",)


@pytest.mark.parametrize(
    ("values", "notices", "excluded"),
    [
        ([("A", "QRCode"), ("B", "Code128")], {"multiple_codes"}, False),
        ([(None, "DataMatrix")], {"unreadable_code"}, False),
        ([(SEPARATOR_VALUE, "QRCode"), ("B", "Code128")], {"multiple_codes"}, True),
        ([(SEPARATOR_VALUE, "Code128")], set(), False),
        ([(SEPARATOR_VALUE, "Code128"), ("OTHER", "Code128")], {"multiple_codes"}, False),
        (
            [(None, "DataMatrix"), ("A", "QRCode"), ("B", "Code128")],
            {"unreadable_code", "multiple_codes"},
            False,
        ),
    ],
)
def test_notices_do_not_block_layout(tmp_path, qr_separators, values, notices, excluded):
    path = pdf(tmp_path, 2)
    obs = observations(path, qr_separators, [values, ()])
    result = propose([path], [obs], qr_separators)
    assert result.status == "ready" and not result.review
    assert {n.reason for n in result.notices} == notices
    assert {n.source_page_id for n in result.notices} <= {"input-1:page:1"}
    assert bool(result.layout.exclusions) == excluded
    assert result.layout.outputs[0].pages == (("1:2",) if excluded else ("1:1", "1:2"))
    assert Proposal.model_validate_json(result.model_dump_json()) == result
    if result.notices:
        invalid = result.model_dump(mode="json")
        invalid["review"] = invalid["notices"]
        with pytest.raises(ValidationError):
            Proposal.model_validate_json(json.dumps(invalid))


@pytest.mark.parametrize(
    "values",
    [
        [(None, "QRCode")],
        [(SEPARATOR_VALUE, "QRCode"), (None, "DataMatrix")],
        [(SEPARATOR_VALUE, "QRCode"), (None, "Code128")],
    ],
)
def test_invalid_separator_candidates_block(tmp_path, qr_separators, values):
    path = pdf(tmp_path, 2)
    result = propose([path], [observations(path, qr_separators, [values, ()])], qr_separators)
    assert result.status == "review_required" and result.layout is None
    assert {r.reason for r in result.review} == {"unreadable_separator_candidate"}
    assert not result.notices


def test_mixed_invalid_candidates_have_separate_findings(tmp_path, qr_separators):
    path = pdf(tmp_path, 1)
    obs = observations(path, qr_separators, [[(None, "QRCode"), (None, "DataMatrix")]])
    result = propose([path], [obs], qr_separators)
    assert {r.reason for r in result.review} == {"unreadable_separator_candidate"}
    assert {n.reason for n in result.notices} == {"unreadable_code"}


def test_missing_coverage_and_sets(tmp_path, profile):
    path = pdf(tmp_path, 2)
    obs = observations(path, profile, [()])
    for sets in ([obs], [], [None]):
        result = propose([path], sets, profile)
        assert {r.reason for r in result.review} == {"missing_observations"}
        assert result.layout is None


@pytest.mark.parametrize("field", ["source_sha256", "profile_sha256", "profile", "observations"])
def test_reject_mismatched_bindings(tmp_path, profile, field):
    path = pdf(tmp_path, 1)
    obs = observations(path, profile, [(SEPARATOR_VALUE,)])
    changes = {
        "source_sha256": "0" * 64,
        "profile_sha256": "0" * 64,
        "profile": ProfileRef(name="foreign", revision=1),
        "observations": (obs.observations[0].model_copy(update={"source_page_id": "foreign"}),),
    }
    with pytest.raises(CaptureError, match="mismatch"):
        propose([path], [obs.model_copy(update={field: changes[field]})], profile)


def test_real_recognition_to_proposal(tmp_path, profile):
    pack, _ = build()
    path = tmp_path / "batch.pdf"
    with pikepdf.open(io.BytesIO(pack)) as source, pikepdf.Pdf.new() as batch:
        for index in (0, 3, 4, 0, 3, 0):
            batch.pages.append(source.pages[index])
        batch.save(path)
    result = propose([path], [recognize_pdf(path, profile)], profile)
    assert result.status == "ready"
    assert [o.pages for o in result.layout.outputs] == [("1:2", "1:3"), ("1:5",)]
    assert len(result.layout.exclusions) == 3


@pytest.mark.parametrize(("review", "notice"), [(False, False), (False, True), (True, False)])
def test_cli_new_files_and_review_exit(tmp_path, profile, review, notice):
    path = pdf(tmp_path, 2)
    codes = (None,) if review else ("A", "B") if notice else (SEPARATOR_VALUE,)
    obs = observations(path, profile, [codes, ()])
    obs_path, profile_path = tmp_path / "observations.json", tmp_path / "profile.json"
    obs_path.write_text(obs.model_dump_json())
    profile_path.write_text(profile.model_dump_json())
    output, layout = tmp_path / "proposal.json", tmp_path / "layout.json"
    args = [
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
    response = CliRunner().invoke(app, args)
    assert response.exit_code == (3 if review else 0), response.output
    assert json.loads(response.stdout)["status"] == ("review_required" if review else "ready")
    assert json.loads(response.stdout)["notice_items"] == int(notice)
    assert layout.exists() is not review
    before = output.read_bytes()
    assert CliRunner().invoke(app, args).exit_code == 1
    assert output.read_bytes() == before
    # #187: an existing target is an output collision, the same path twice a wrong request.
    existing = CliRunner().invoke(app, ["--error-format", "json", *args])
    assert json.loads(existing.stderr.splitlines()[-1])["code"] == "OUTPUT_EXISTS"
    if not review:  # a proposal that needs review writes no layout, so nothing collides
        same = [*args[:-3], str(tmp_path / "new.json"), "--layout", str(tmp_path / "new.json")]
        twice = CliRunner().invoke(app, ["--error-format", "json", *same])
        assert json.loads(twice.stderr.splitlines()[-1])["code"] == "REJECTED"
        assert twice.exit_code == 1 and not (tmp_path / "new.json").exists()


def test_cli_existing_layout_does_not_publish_proposal(tmp_path, profile):
    path = pdf(tmp_path, 1)
    obs = observations(path, profile, [()])
    obs_path, profile_path = tmp_path / "obs.json", tmp_path / "profile.json"
    obs_path.write_text(obs.model_dump_json())
    profile_path.write_text(profile.model_dump_json())
    layout = tmp_path / "layout.json"
    layout.symlink_to(profile_path)
    output = tmp_path / "proposal.json"
    result = CliRunner().invoke(
        app,
        [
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
        ],
    )
    assert result.exit_code == 1 and not output.exists()
    assert profile_path.read_text() == profile.model_dump_json()
