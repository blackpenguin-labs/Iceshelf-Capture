"""Version-1 results stay inspectable, but cannot bypass the version-2 gate."""

import json

import pytest
from test_textlayer import layer_run  # noqa: F401
from typer.testing import CliRunner

from iceshelf_capture.cli import app
from iceshelf_capture.publication import canonical_json, sha256
from iceshelf_capture.status import run_status

pytestmark = pytest.mark.tessdata


@pytest.mark.parametrize("version", [1, 2])
def test_legacy_status_read_only_and_apply_rejected(request, tmp_path, version):
    _, _, run, observation, plan, target, _ = request.getfixturevalue("layer_run")
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    raw_plan = json.loads(plan.model_dump_json())
    raw_plan["schema_version"] = f"textlayer-plan/{version}"
    if version == 1:
        for binding in raw_plan["observations"]:
            del binding["profile_content"]
        for output in raw_plan["outputs"]:
            for page in output["pages"]:
                del page["ocr_confidence"], page["min_confidence"]
    digest = sha256(canonical_json({k: v for k, v in raw_plan.items() if k != "plan_digest"}))
    raw_plan["plan_digest"] = digest
    (legacy / "plan.json").write_bytes(canonical_json(raw_plan) + b"\n")
    manifest = json.loads((target / "manifest.json").read_bytes())
    manifest.update(
        schema_version=f"textlayer-manifest/{version}",
        plan_digest=digest,
        observations=raw_plan["observations"],
    )
    for result, output in zip(manifest["outputs"], raw_plan["outputs"], strict=True):
        result["output"] = output
    (legacy / "manifest.json").write_bytes(canonical_json(manifest) + b"\n")
    (legacy / "searchable-1.pdf").write_bytes((target / "searchable-1.pdf").read_bytes())
    receipt = json.loads((target / "COMPLETE").read_bytes())
    receipt.update(
        plan_digest=digest, manifest_sha256=sha256((legacy / "manifest.json").read_bytes())
    )
    (legacy / "COMPLETE").write_bytes(canonical_json(receipt) + b"\n")
    assert run_status(legacy).state == "complete"
    new_dir = tmp_path / "new"
    result = CliRunner().invoke(
        app,
        [
            "textlayer",
            "apply",
            str(legacy / "plan.json"),
            "--run",
            str(run),
            "--observations",
            str(observation),
            "--output-dir",
            str(new_dir),
        ],
    )
    assert result.exit_code == 1
    assert "textlayer-plan/3" in result.output
    assert not new_dir.exists()
