"""Independent content and integrity checks for plan/2 and manifest/2."""

import json

import pikepdf
import pytest
from pydantic import ValidationError
from test_processing import independent_contents
from typer.testing import CliRunner

from iceshelf_capture.cli import app
from iceshelf_capture.core import (
    CaptureError,
    apply_plan,
    canonical_json,
    create_plan,
    digest_plan,
    inspect_pdf,
    sha256,
)
from iceshelf_capture.models import ExcludePage, Plan, PlanV2, RotatePage, plan_adapter


def resign(plan):
    return plan.model_copy(update={"plan_digest": digest_plan(plan)})


@pytest.mark.parametrize(
    ("order", "exclusions", "rotations", "expected_order", "expected_rotations"),
    [
        ((3, 1, 2), None, (), [3, 1, 2], [0, 0, 90]),
        (None, ((2, "  duplicate scan  "),), (), [1, 3], [0, 0]),
        ((2, 1), ((3, "not needed"),), ((2, 90), (1, 270)), [2, 1], [180, 270]),
    ],
)
def test_v2_content_provenance_and_receipt(
    source, tmp_path, order, exclusions, rotations, expected_order, expected_rotations
):
    original_hash = sha256(source.read_bytes())
    before, _ = independent_contents(source)
    inventory = inspect_pdf(source)
    plan = create_plan(source, rotations, order=order, exclusions=exclusions)
    assert isinstance(plan, PlanV2)
    assert plan_adapter.validate_json(plan.model_dump_json()) == plan
    output = tmp_path / "out"
    manifest = apply_plan(plan, source, output)
    texts, angles = independent_contents(output / "result.pdf")
    assert texts == [before[number - 1] for number in expected_order]
    assert angles == expected_rotations
    assert sha256(source.read_bytes()) == original_hash
    assert manifest.schema_version == "manifest/2"
    assert [item.source_page_id for item in manifest.pages] == [
        inventory.pages[number - 1].page_id for number in expected_order
    ]
    assert [item.occurrence_id for item in manifest.pages] == [
        f"output-1:page:{number}" for number in range(1, len(texts) + 1)
    ]
    assert [item.output_page_number for item in manifest.pages] == list(range(1, len(texts) + 1))
    for recorded, (number, reason) in zip(manifest.excluded, exclusions or (), strict=True):
        assert recorded.source_page_id == inventory.pages[number - 1].page_id
        assert recorded.source_page_number == number
        assert recorded.reason == reason.strip()
    accounted = [item.source_page_id for item in manifest.pages + manifest.excluded]
    assert len(accounted) == len(set(accounted)) == len(inventory.pages)
    assert set(accounted) == {page.page_id for page in inventory.pages}
    receipt = json.loads((output / "COMPLETE").read_bytes())
    assert receipt == {
        "schema_version": "completion/1",
        "plan_digest": plan.plan_digest,
        "output_sha256": sha256((output / "result.pdf").read_bytes()),
        "manifest_sha256": sha256((output / "manifest.json").read_bytes()),
    }
    assert json.loads((output / "manifest.json").read_bytes()) == manifest.model_dump(mode="json")
    assert plan_adapter.validate_json((output / "plan.json").read_bytes()) == plan


@pytest.mark.parametrize(
    "kwargs",
    [
        {"order": (1, 2)},
        {"order": (1, 1, 2, 3)},
        {"order": (0, 1, 2, 3)},
        {"order": (1, 2, 4)},
        {"order": ()},
        {"exclusions": ((1, "a"), (2, "b"), (3, "c"))},
        {"exclusions": ((2, ""),)},
        {"exclusions": ((2, " \t "),)},
        {"exclusions": ((2, "x" * 501),)},
        {"exclusions": ((2, "a"), (2, "b"))},
        {"exclusions": ((4, "unknown"),)},
        {"order": (1, 2, 3), "exclusions": ((2, "contradiction"),)},
        {"exclusions": ((2, "omitted"),), "rotations": ((2, 90),)},
    ],
)
def test_invalid_v2_creation(source, kwargs):
    with pytest.raises((CaptureError, ValidationError)):
        create_plan(source, **kwargs)


@pytest.mark.parametrize(
    "kind",
    [
        "missing",
        "duplicate",
        "unknown",
        "empty",
        "rotation_excluded",
        "rotation_unknown",
        "rotation_duplicate",
        "reason_empty",
        "reason_long",
        "exclusion_duplicate",
        "contradiction",
        "number",
        "occurrence",
        "exclusion_unknown",
    ],
)
def test_resigned_invalid_v2_is_rejected_before_output_creation(source, tmp_path, kind):
    plan = create_plan(source, order=(3, 1), exclusions=((2, "blank"),))
    mappings = plan.output_mapping
    excluded = plan.exclusions[0]
    changes = {
        "missing": {"output_mapping": mappings[:1]},
        "duplicate": {"output_mapping": (mappings[0], mappings[0])},
        "unknown": {
            "output_mapping": (
                mappings[0],
                mappings[1].model_copy(update={"source_page_id": "unknown"}),
            )
        },
        "empty": {"output_mapping": ()},
        "rotation_excluded": {
            "rotations": (RotatePage(source_page_id=excluded.source_page_id, delta_clockwise=90),)
        },
        "rotation_unknown": {
            "rotations": (RotatePage(source_page_id="unknown", delta_clockwise=90),)
        },
        "rotation_duplicate": {
            "rotations": (
                RotatePage(source_page_id=mappings[0].source_page_id, delta_clockwise=90),
            )
            * 2
        },
        "reason_empty": {"exclusions": (excluded.model_copy(update={"reason": " "}),)},
        "reason_long": {"exclusions": (excluded.model_copy(update={"reason": "x" * 501}),)},
        "exclusion_duplicate": {"exclusions": (excluded, excluded)},
        "contradiction": {
            "exclusions": (
                excluded,
                ExcludePage(source_page_id=mappings[0].source_page_id, reason="also excluded"),
            )
        },
        "number": {
            "output_mapping": (
                mappings[0].model_copy(update={"output_page_number": 2}),
                mappings[1],
            )
        },
        "occurrence": {
            "output_mapping": (
                mappings[0].model_copy(update={"occurrence_id": "wrong"}),
                mappings[1],
            )
        },
        "exclusion_unknown": {
            "exclusions": (excluded.model_copy(update={"source_page_id": "unknown"}),)
        },
    }[kind]
    plan = resign(plan.model_copy(update=changes))
    with pytest.raises((CaptureError, ValidationError)):
        apply_plan(plan, source, tmp_path / "out")
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("kind", ["stale", "digest"])
def test_v2_snapshot_and_digest_binding(source, tmp_path, kind):
    plan = create_plan(source, order=(3, 2, 1))
    if kind == "stale":
        source.write_bytes(source.read_bytes() + b"\n% changed\n")
    else:
        plan = plan.model_copy(
            update={
                "rotations": (
                    RotatePage(
                        source_page_id=plan.output_mapping[0].source_page_id, delta_clockwise=90
                    ),
                )
            }
        )
    with pytest.raises(CaptureError, match="differs" if kind == "stale" else "digest"):
        apply_plan(plan, source, tmp_path / "out")
    assert not (tmp_path / "out/COMPLETE").exists()


@pytest.mark.parametrize("failure", ["publication", "postcheck_count", "postcheck_rotation"])
def test_v2_failure_does_not_publish_complete(source, tmp_path, monkeypatch, failure):
    from iceshelf_capture import resume

    plan = create_plan(source, order=(3, 1), exclusions=((2, "blank"),))
    original = sha256(source.read_bytes())
    if failure == "publication":

        def fail(*args, **kwargs):
            raise OSError("injected failure")

        monkeypatch.setattr(resume.Run, "json", fail)
        error = OSError
    else:
        real_inventory = resume.inventory_snapshot_result

        def bad_inventory(data, **kwargs):
            checked = real_inventory(data, **kwargs)
            result = checked.inventory
            if result.source.sha256 != original:
                if failure == "postcheck_count":
                    return checked.model_copy(
                        update={
                            "inventory": result.model_copy(
                                update={
                                    "source": result.source.model_copy(update={"page_count": 3})
                                }
                            )
                        }
                    )
                changed = result.pages[0].model_copy(update={"rotation_clockwise": 90})
                return checked.model_copy(
                    update={
                        "inventory": result.model_copy(
                            update={"pages": (changed, *result.pages[1:])}
                        )
                    }
                )
            return checked

        monkeypatch.setattr(resume, "inventory_snapshot_result", bad_inventory)
        error = CaptureError
    with pytest.raises(error):
        apply_plan(plan, source, tmp_path / "out")
    assert not (tmp_path / "out/COMPLETE").exists()
    assert sha256(source.read_bytes()) == original


@pytest.mark.parametrize("kind", ["directory", "source", "symlink", "dangling"])
def test_v2_no_clobber(source, tmp_path, kind):
    plan = create_plan(source, order=(3, 1, 2))
    original = source.read_bytes()
    target = tmp_path / "out"
    if kind == "directory":
        target.mkdir()
    elif kind == "source":
        target = source
    else:
        target.symlink_to(source if kind == "symlink" else tmp_path / "absent")
    with pytest.raises(FileExistsError):
        apply_plan(plan, source, target)
    assert source.read_bytes() == original


def test_v2_inherited_rotation_after_reorder(source, tmp_path):
    inherited = tmp_path / "inherited.pdf"
    with pikepdf.open(source) as pdf:
        for page in pdf.pages:
            if "/Rotate" in page.obj:
                del page.obj["/Rotate"]
        pdf.Root.Pages.Rotate = 270
        pdf.save(inherited)
    before, _ = independent_contents(inherited)
    plan = create_plan(inherited, ((3, 90),), order=(3, 1), exclusions=((2, "blank"),))
    apply_plan(plan, inherited, tmp_path / "out")
    texts, angles = independent_contents(tmp_path / "out/result.pdf")
    assert texts == [before[2], before[0]]
    assert angles == [0, 270]


def test_v2_pdf_publication_is_exclusive(source, tmp_path, monkeypatch):
    from iceshelf_capture import resume

    plan = create_plan(source, order=(3, 1, 2))
    real_link = resume.os.link

    def collide(temporary, target):
        if target.name == "result.pdf":
            target.symlink_to(source)
        real_link(temporary, target)

    original = sha256(source.read_bytes())
    monkeypatch.setattr(resume.os, "link", collide)
    with pytest.raises(FileExistsError):
        apply_plan(plan, source, tmp_path / "out")
    assert not (tmp_path / "out/COMPLETE").exists()
    assert sha256(source.read_bytes()) == original


def test_rotation_only_v1_bytes_unchanged(source):
    inventory = inspect_pdf(source)
    # Original plan/1 algorithm, independent of the refactored creation path.
    value = {
        "schema_version": "plan/1",
        "source": inventory.source.model_dump(mode="json"),
        "operations": [
            {
                "operation": "rotate_page",
                "source_page_id": inventory.pages[1].page_id,
                "delta_clockwise": 90,
            }
        ],
        "output_mapping": [
            {
                "occurrence_id": f"output-1:page:{page.page_number}",
                "output_page_number": page.page_number,
                "source_page_id": page.page_id,
            }
            for page in inventory.pages
        ],
    }
    value["plan_digest"] = sha256(canonical_json(value))
    plan = create_plan(source, ((2, 90),))
    assert isinstance(plan, Plan)
    assert canonical_json(plan.model_dump(mode="json")) == canonical_json(value)


def test_cli_v2_end_to_end(source, tmp_path):
    runner = CliRunner()
    plan_file = tmp_path / "plan.json"
    result = runner.invoke(
        app,
        [
            "plan",
            "create",
            str(source),
            "--output",
            str(plan_file),
            "--order",
            "2,1",
            "--exclude",
            "3: not relevant: appendix ",
            "--rotate",
            "2:90",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "Error:" not in result.stderr
    plan = plan_adapter.validate_json(plan_file.read_bytes())
    assert isinstance(plan, PlanV2)
    result = runner.invoke(
        app,
        ["apply", str(plan_file), "--input", str(source), "--output-dir", str(tmp_path / "out")],
    )
    assert result.exit_code == 0, result.output
    assert "Error:" not in result.stderr
    texts, rotations = independent_contents(tmp_path / "out/result.pdf")
    before, _ = independent_contents(source)
    assert texts == [before[1], before[0]]
    assert rotations == [180, 0]
    manifest = json.loads((tmp_path / "out/manifest.json").read_bytes())
    assert manifest["excluded"][0]["reason"] == "not relevant: appendix"


def test_v2_reorder_keeps_inherited_mediabox_and_resources(source, tmp_path):
    inherited = tmp_path / "inherited.pdf"
    with pikepdf.open(source) as pdf:
        pages = pdf.Root.Pages
        pages.MediaBox = pdf.pages[0].obj.MediaBox
        pages.Resources = pdf.pages[0].obj.Resources
        for page in pdf.pages:
            del page.obj["/MediaBox"]
            del page.obj["/Resources"]
        pdf.save(inherited)
    before, _ = independent_contents(inherited)
    plan = create_plan(inherited, order=(3, 1, 2), exclusions=())
    apply_plan(plan, inherited, tmp_path / "out")
    texts, _ = independent_contents(tmp_path / "out/result.pdf")
    assert texts == [before[2], before[0], before[1]]
    assert all("SYNTHETIC PAGE" in text for text in texts)
    assert [page.media_box for page in inspect_pdf(tmp_path / "out/result.pdf").pages] == [
        (0.0, 0.0, 300.0, 400.0)
    ] * 3


@pytest.mark.parametrize(
    "arguments",
    [
        ["--order", "1"],
        ["--order", "bad"],
        ["--order", ""],
        ["--exclude", "bad"],
        ["--exclude", "2:"],
        ["--exclude", "2:blank", "--rotate", "2:90"],
        ["--order", "3,1,+2"],
        ["--order", "3,1,\u0662"],
        ["--order", "3, 1,2"],
        ["--exclude", "1_0:blank"],
        ["--rotate", "2:+90"],
    ],
)
def test_cli_v2_errors(source, tmp_path, arguments):
    result = CliRunner().invoke(
        app, ["plan", "create", str(source), "--output", str(tmp_path / "plan.json"), *arguments]
    )
    assert result.exit_code == 1
    assert result.stdout == ""
    assert "Error:" in result.stderr
    assert not (tmp_path / "plan.json").exists()


def test_cli_unknown_schema_rejected(source, tmp_path):
    plan = create_plan(source, order=(3, 1, 2)).model_dump(mode="json")
    plan["schema_version"] = "plan/999"
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(plan))
    result = CliRunner().invoke(
        app, ["apply", str(path), "--input", str(source), "--output-dir", str(tmp_path / "out")]
    )
    assert result.exit_code == 1
    assert result.stdout == ""
    assert "Error:" in result.stderr
    assert not (tmp_path / "out").exists()
