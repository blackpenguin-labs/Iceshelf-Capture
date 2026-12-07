import io
import json
from pathlib import Path

import pikepdf
import pypdfium2 as pdfium
import pytest
from pydantic import ValidationError

from iceshelf_capture.core import (
    CaptureError,
    apply_plan,
    create_plan,
    digest_plan,
    inspect_pdf,
    sha256,
    write_new_json,
)
from iceshelf_capture.models import Plan


def independent_contents(path: Path) -> tuple[list[str], list[int]]:
    with pdfium.PdfDocument(path) as pdf:
        texts, rotations = [], []
        for index in range(len(pdf)):
            page = pdf[index]
            try:
                rotations.append(page.get_rotation())
                text_page = page.get_textpage()
                try:
                    texts.append(text_page.get_text_range())
                finally:
                    text_page.close()
            finally:
                page.close()
    return texts, rotations


def resign(plan: Plan) -> Plan:
    """Exercise semantic validation with a matching digest; hashes are not signatures."""
    return plan.model_copy(update={"plan_digest": digest_plan(plan)})


def test_inventory_identity_uses_bytes_and_index(source, tmp_path):
    inventory = inspect_pdf(source)
    renamed = tmp_path / "renamed.pdf"
    renamed.write_bytes(source.read_bytes())
    assert inspect_pdf(renamed) == inventory
    assert inventory.source.sha256 == sha256(source.read_bytes())
    assert inventory.source.size_bytes == source.stat().st_size
    assert inventory.source.page_count == 3
    assert len({page.page_id for page in inventory.pages}) == 3
    assert [page.page_number for page in inventory.pages] == [1, 2, 3]
    assert [page.rotation_clockwise for page in inventory.pages] == [0, 90, 0]
    assert inventory.pages[0].media_box == (0.0, 0.0, 300.0, 400.0)


def test_plan_round_trip_and_success_preserve_content_order_and_original(source, tmp_path):
    original = source.read_bytes()
    before_text, before_rotations = independent_contents(source)
    plan = create_plan(source, ((2, 90),))
    assert plan.operations[0].source_page_id.endswith(":page:2")
    assert digest_plan(plan) == plan.plan_digest
    plan = Plan.model_validate_json(plan.model_dump_json())
    output = tmp_path / "result"
    manifest = apply_plan(plan, source, output)
    after_text, after_rotations = independent_contents(output / "result.pdf")
    assert after_text == before_text
    assert all(f"SYNTHETIC PAGE {index}" in text for index, text in enumerate(after_text, 1))
    assert before_rotations == [0, 90, 0]
    assert after_rotations == [0, 180, 0]
    assert source.read_bytes() == original
    assert [page.source_page_id for page in manifest.pages] == [
        page.source_page_id for page in plan.output_mapping
    ]
    assert [page.output_page_number for page in manifest.pages] == [1, 2, 3]
    assert [page.delta_clockwise for page in manifest.pages] == [0, 90, 0]
    completion = json.loads((output / "COMPLETE").read_bytes())
    assert completion["output_sha256"] == sha256((output / "result.pdf").read_bytes())
    assert completion["manifest_sha256"] == sha256((output / "manifest.json").read_bytes())
    assert Plan.model_validate_json((output / "plan.json").read_bytes()) == plan


def test_inherited_rotation_is_resolved(source, tmp_path):
    with pikepdf.open(source) as pdf:
        for page in pdf.pages:
            if "/Rotate" in page.obj:
                del page.obj["/Rotate"]
        pdf.Root.Pages.Rotate = 270
        inherited = tmp_path / "inherited.pdf"
        pdf.save(inherited)
    assert [page.rotation_clockwise for page in inspect_pdf(inherited).pages] == [270] * 3
    apply_plan(create_plan(inherited, ((2, 90),)), inherited, tmp_path / "out")
    assert independent_contents(tmp_path / "out/result.pdf")[1] == [270, 0, 270]


@pytest.mark.parametrize(
    "rotations", [((0, 90),), ((4, 90),), ((2, 45),), ((2, -90),), ((2, 90), (2, 180)), ()]
)
def test_invalid_requested_operations_are_rejected(source, rotations):
    with pytest.raises(CaptureError):
        create_plan(source, rotations)


def test_changed_input_is_rejected_before_output_creation(source, tmp_path):
    plan = create_plan(source, ((2, 90),))
    source.write_bytes(source.read_bytes() + b"\n% changed\n")
    with pytest.raises(CaptureError, match="differs"):
        apply_plan(plan, source, tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_edited_plan_digest_is_rejected(source, tmp_path):
    plan = create_plan(source, ((2, 90),))
    operation = plan.operations[0].model_copy(update={"delta_clockwise": 180})
    edited = plan.model_copy(update={"operations": (operation,)})
    with pytest.raises(CaptureError, match="digest"):
        apply_plan(edited, source, tmp_path / "out")


def test_unknown_page_reference_is_rejected_even_with_matching_digest(source, tmp_path):
    plan = create_plan(source, ((2, 90),))
    operation = plan.operations[0].model_copy(update={"source_page_id": "nonexistent"})
    edited = resign(plan.model_copy(update={"operations": (operation,)}))
    with pytest.raises(CaptureError, match="unknown source page"):
        apply_plan(edited, source, tmp_path / "out")


@pytest.mark.parametrize("kind", ["omit", "duplicate", "reorder"])
def test_unaccounted_or_reordered_pages_are_rejected(source, tmp_path, kind):
    plan = create_plan(source, ((2, 90),))
    mappings = plan.output_mapping
    changed = {
        "omit": mappings[:-1],
        "duplicate": (mappings[0], mappings[0], mappings[2]),
        "reorder": tuple(reversed(mappings)),
    }[kind]
    edited = resign(plan.model_copy(update={"output_mapping": changed}))
    with pytest.raises(CaptureError, match="mapping"):
        apply_plan(edited, source, tmp_path / "out")


def test_unsupported_schema_is_rejected(source):
    value = create_plan(source, ((2, 90),)).model_dump(mode="json")
    value["schema_version"] = "plan/999"
    with pytest.raises(ValidationError):
        Plan.model_validate_json(json.dumps(value))


@pytest.mark.parametrize("kind", ["input", "directory", "symlink", "dangling_symlink"])
def test_existing_or_alias_output_is_never_overwritten(source, tmp_path, kind):
    plan = create_plan(source, ((2, 90),))
    original = source.read_bytes()
    target = tmp_path / "out"
    if kind == "input":
        target = source
    elif kind == "directory":
        target.mkdir()
    else:
        target.symlink_to(source if kind == "symlink" else tmp_path / "absent")
    with pytest.raises(FileExistsError):
        apply_plan(plan, source, target)
    assert source.read_bytes() == original


def test_plan_file_publication_never_overwrites(source, tmp_path):
    plan = create_plan(source, ((2, 90),))
    original = source.read_bytes()
    alias = tmp_path / "alias.json"
    alias.symlink_to(source)
    with pytest.raises(FileExistsError):
        write_new_json(alias, plan.model_dump(mode="json"))
    assert source.read_bytes() == original
    assert not list(tmp_path.glob(".spdf-*"))


def test_failure_does_not_publish_a_completed_result(source, tmp_path, monkeypatch):
    plan = create_plan(source, ((2, 90),))
    original = source.read_bytes()

    def fail(*args, **kwargs):
        raise OSError("injected disk failure")

    monkeypatch.setattr("iceshelf_capture.resume.Run.json", fail)
    with pytest.raises(OSError, match="disk failure"):
        apply_plan(plan, source, tmp_path / "out")
    assert not (tmp_path / "out/COMPLETE").exists()
    assert source.read_bytes() == original


def test_empty_or_oversized_input_is_rejected(tmp_path, monkeypatch):
    path = tmp_path / "invalid.pdf"
    path.write_bytes(b"")
    with pytest.raises(CaptureError):
        inspect_pdf(path)
    path.write_bytes(b"too large")
    monkeypatch.setattr("iceshelf_capture.pdf_io.MAX_INPUT_BYTES", 3)
    with pytest.raises(CaptureError):
        inspect_pdf(path)


def test_malformed_and_encrypted_inputs_are_rejected(source, tmp_path):
    bad = tmp_path / "malformed.pdf"
    bad.write_bytes(b"not a PDF")
    with pytest.raises(CaptureError, match="INPUT_REJECTED"):
        inspect_pdf(bad)
    with pikepdf.open(source) as pdf:
        data = io.BytesIO()
        pdf.save(data, encryption=pikepdf.Encryption(owner="owner", user=""))
    encrypted = tmp_path / "encrypted.pdf"
    encrypted.write_bytes(data.getvalue())
    with pytest.raises(CaptureError, match="Encrypted"):
        inspect_pdf(encrypted)
