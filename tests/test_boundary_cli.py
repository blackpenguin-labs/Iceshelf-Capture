"""CLI input ordering, bounded never-echo validation, and layout extraction."""

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from iceshelf_capture.cli import app
from iceshelf_capture.models_boundary import BoundarySetV2, BoundaryV2
from tests.test_boundary_models import boundary_set, policy
from tests.test_proposals import observations, pdf
from tests.test_proposals import profile as separator_profile

profile = separator_profile


def arguments(tmp_path, profile, *, release="automatic", inputs=1):
    path = pdf(tmp_path, 2)
    obs = observations(path, profile, [(), ()])
    for filename, model in (
        ("profile", profile),
        ("observations", obs),
        ("policy", policy(release=release)),
        ("boundaries", boundary_set(path, ["continues", "starts_document"])),
    ):
        (tmp_path / f"{filename}.json").write_text(model.model_dump_json())
    args = [
        "propose",
        *[str(path)] * inputs,
        "--observations",
        str(tmp_path / "observations.json"),
        "--profile",
        str(tmp_path / "profile.json"),
        "--output",
        str(tmp_path / "proposal.json"),
        "--layout",
        str(tmp_path / "layout.json"),
        "--isolation",
        "limits-only",
    ]
    if inputs == 2:
        args += ["--observations", str(tmp_path / "observations.json")]
    return args


@pytest.mark.parametrize("release", ["automatic", "review"])
def test_cli_proposal_and_layout(tmp_path, profile, release):
    args = arguments(tmp_path, profile, release=release)
    args += [
        "--boundary-policy",
        str(tmp_path / "policy.json"),
        "--boundaries",
        str(tmp_path / "boundaries.json"),
    ]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == (0 if release == "automatic" else 3), result.output
    proposal = json.loads((tmp_path / "proposal.json").read_bytes())
    assert proposal["schema_version"] == "proposal/2"
    assert (tmp_path / "layout.json").exists() == (release == "automatic")
    if release == "automatic":
        assert json.loads((tmp_path / "layout.json").read_bytes()) == proposal["layout"]


def test_cli_accepts_boundary_v2(tmp_path, profile):
    args = arguments(tmp_path, profile)
    path = tmp_path / "boundaries.json"
    old = boundary_set(Path(args[1]), ["undecided", "starts_document"])
    first, second = old.boundaries
    new = BoundarySetV2(
        source_sha256=old.source_sha256,
        producer=old.producer,
        boundaries=(
            BoundaryV2(
                **first.model_dump(), comparison_page_id=None, undecided_reason="no_comparison"
            ),
            BoundaryV2(
                **second.model_dump(),
                comparison_page_id=first.source_page_id,
                undecided_reason=None,
            ),
        ),
    )
    path.write_text(new.model_dump_json())
    args += ["--boundary-policy", str(tmp_path / "policy.json"), "--boundaries", str(path)]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    assert json.loads((tmp_path / "proposal.json").read_bytes())["schema_version"] == "proposal/3"


@pytest.mark.parametrize(
    "failure",
    [
        "missing_policy",
        "missing_sets",
        "too_many",
        "invalid_set",
        "invalid_policy",
        "large_set",
        "large_policy",
    ],
)
def test_cli_errors_never_echo(tmp_path, profile, failure):
    args = arguments(tmp_path, profile)
    if failure != "missing_policy":
        args += ["--boundary-policy", str(tmp_path / "policy.json")]
    if failure != "missing_sets":
        args += ["--boundaries", str(tmp_path / "boundaries.json")]
    if failure == "too_many":
        args += ["--boundaries", str(tmp_path / "boundaries.json")]
    if failure.startswith("invalid_") or failure.startswith("large_"):
        filename = "policy" if failure.endswith("policy") else "boundaries"
        content = '{"PRIVATE_PAGE_TEXT":"sensitive"}'
        if failure.startswith("large_"):
            content += " " * (8 * 1024 * 1024)
        (tmp_path / f"{filename}.json").write_text(content)
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 1, result.output
    assert "PRIVATE_PAGE_TEXT" not in result.output and "sensitive" not in result.output
    assert not (tmp_path / "proposal.json").exists()


def test_cli_repeatable_input_order(tmp_path, profile):
    args = arguments(tmp_path, profile, inputs=2)
    original = (tmp_path / "boundaries.json").read_text()
    second = json.loads(original)
    second["boundaries"][1]["decision"] = "continues"
    (tmp_path / "second.json").write_text(json.dumps(second))
    args += [
        "--boundary-policy",
        str(tmp_path / "policy.json"),
        "--boundaries",
        str(tmp_path / "boundaries.json"),
        "--boundaries",
        str(tmp_path / "second.json"),
    ]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    layout = json.loads((tmp_path / "layout.json").read_bytes())
    assert [item["pages"] for item in layout["outputs"]] == [["1:1"], ["1:2"], ["2:1", "2:2"]]
