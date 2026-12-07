"""plan/3 execution: independent PDFium content, provenance, and group receipts."""

import json

import pytest
from batch_helpers import make_input, make_plan
from test_processing import independent_contents
from typer.testing import CliRunner

from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.cli import app
from iceshelf_capture.models_batch import CompletionV2, ManifestV3, PlanV3
from iceshelf_capture.publication import sha256


@pytest.mark.parametrize("scenario", ["split", "merge", "identical", "copy_rotate_exclude"])
def test_batch_content_and_group_receipt(tmp_path, scenario):
    a = make_input(tmp_path / "a.pdf", "A")
    b = make_input(tmp_path / "b.pdf", "B")
    paths = [a]
    exclusions = ()
    if scenario == "split":
        outputs = [[(1, 2, 0, False)], [(1, 1, 0, False)]]
        expected = [(["BATCH A PAGE 2"], [0]), (["BATCH A PAGE 1"], [0])]
    elif scenario == "merge":
        paths = [a, b]
        outputs = [[(2, 2, 0, False), (1, 1, 0, False), (2, 1, 90, False), (1, 2, 0, False)]]
        expected = [
            (
                ["BATCH B PAGE 2", "BATCH A PAGE 1", "BATCH B PAGE 1", "BATCH A PAGE 2"],
                [0, 0, 90, 0],
            )
        ]
    elif scenario == "identical":
        paths = [a, a]
        outputs = [[(2, 1, 0, False), (1, 1, 0, False), (2, 2, 0, False), (1, 2, 0, False)]]
        expected = [
            (["BATCH A PAGE 1", "BATCH A PAGE 1", "BATCH A PAGE 2", "BATCH A PAGE 2"], [0, 0, 0, 0])
        ]
    else:
        paths = [a, b]
        outputs = [
            [(1, 1, 90, False), (2, 2, 0, False), (1, 1, 180, True)],
            [(1, 1, 270, True), (2, 1, 0, False)],
        ]
        exclusions = ((1, 2, "deliberately omitted"),)
        expected = [
            (["BATCH A PAGE 1", "BATCH B PAGE 2", "BATCH A PAGE 1"], [90, 0, 180]),
            (["BATCH A PAGE 1", "BATCH B PAGE 1"], [270, 0]),
        ]
    originals = [path.read_bytes() for path in paths]
    plan = make_plan(paths, outputs, exclusions)
    out = tmp_path / "out"
    manifest = apply_batch_plan(plan, paths, out)
    assert ManifestV3.model_validate_json((out / "manifest.json").read_bytes()) == manifest
    assert PlanV3.model_validate_json((out / "plan.json").read_bytes()) == plan
    assert manifest.inputs == plan.inputs
    assert manifest.engine_versions["isolation"] in ("strict", "limits-only")
    receipt = CompletionV2.model_validate_json((out / "COMPLETE").read_bytes())
    assert receipt.plan_digest == manifest.plan_digest == plan.plan_digest
    assert receipt.manifest_sha256 == sha256((out / "manifest.json").read_bytes())
    assert len(receipt.outputs) == len(expected)
    for j, (result, (texts, angles), completed) in enumerate(
        zip(manifest.outputs, expected, receipt.outputs, strict=True), 1
    ):
        path = out / f"result-{j}.pdf"
        actual_texts, rotations = independent_contents(path)
        assert [text.strip() for text in actual_texts] == texts
        assert rotations == angles
        assert result.page_count == len(texts)
        assert completed.file_name == result.file_name == path.name
        assert completed.sha256 == result.sha256 == sha256(path.read_bytes())
        for n, (applied, (k, page, delta, copy)) in enumerate(
            zip(result.pages, outputs[j - 1], strict=True), 1
        ):
            assert applied.occurrence_id == f"output-{j}:page:{n}"
            assert applied.output_page_number == n
            assert applied.source_page_id == f"input-{k}:page:{page}"
            assert applied.input_id == f"input-{k}"
            assert applied.source_page_number == page
            assert applied.rotation_before_clockwise == 0
            assert applied.delta_clockwise == applied.rotation_after_clockwise == delta
            assert applied.is_copy == copy
    assert [(item.source_page_id, item.reason) for item in manifest.excluded] == [
        (f"input-{k}:page:{page}", reason) for k, page, reason in exclusions
    ]
    assert [path.read_bytes() for path in paths] == originals


def test_merge_output_can_exceed_per_input_page_limit(tmp_path):
    paths = [
        make_input(tmp_path / "a.pdf", "A", count=501),
        make_input(tmp_path / "b.pdf", "B", count=501),
    ]
    plan = make_plan(paths, [[(k, page, 0, False) for k in (1, 2) for page in range(1, 502)]])
    out = tmp_path / "out"
    manifest = apply_batch_plan(plan, paths, out)
    texts, rotations = independent_contents(out / "result-1.pdf")
    assert [text.strip() for text in texts] == [
        f"BATCH {label} PAGE {page}" for label in ("A", "B") for page in range(1, 502)
    ]
    assert rotations == [0] * 1002
    assert manifest.outputs[0].page_count == 1002
    assert (out / "COMPLETE").is_file()


def test_cli_batch_apply(tmp_path):
    paths = [make_input(tmp_path / "a.pdf", "A"), make_input(tmp_path / "b.pdf", "B")]
    plan = make_plan(
        paths, [[(2, 1, 0, False), (1, 1, 0, False)]], ((1, 2, "omit"), (2, 2, "omit"))
    )
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(plan.model_dump_json())
    out = tmp_path / "out"
    result = CliRunner().invoke(
        app,
        [
            "apply",
            str(plan_file),
            "--input",
            str(paths[0]),
            "--input",
            str(paths[1]),
            "--output-dir",
            str(out),
            "--isolation",
            "limits-only",
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload == {
        "output_dir": str(out),
        "complete": True,
        "output_files": ["result-1.pdf"],
        "plan_digest": plan.plan_digest,
    }
    assert (out / "COMPLETE").is_file()
    assert [text.strip() for text in independent_contents(out / "result-1.pdf")[0]] == [
        "BATCH B PAGE 1",
        "BATCH A PAGE 1",
    ]
