"""Composition attributes catalog loss to precisely the source/output pairs in the plan."""

import json

import pikepdf
import pytest
from pydantic import ValidationError

from iceshelf_capture.batch_compose import create_batch_plan, parse_layout
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.feature_status import report_adapter
from tests.support_matrix_helpers import identity_pdf, with_annotation


def catalog(pdf):
    pdf.Root.Lang = "synthetic-language"
    pdf.Root.URI = pikepdf.Dictionary(Base="https://base.invalid/private/")
    pdf.Root.SyntheticPrivateKey = pikepdf.Dictionary(PrivateValue="confidential")
    pdf.Root.Names = pikepdf.Dictionary(
        Dests=pikepdf.Dictionary(), OtherPrivate=pikepdf.Dictionary()
    )
    with_annotation(
        pdf,
        1,
        pikepdf.Dictionary(
            Subtype=pikepdf.Name.Link,
            Rect=[0, 0, 10, 10],
            A=pikepdf.Dictionary(S=pikepdf.Name.URI, URI="relative.pdf"),
        ),
    )


def test_mixed_sources_exclusions_and_copies_bind_private_losses(tmp_path):
    paths = [identity_pdf(tmp_path / "a.pdf", change=catalog), identity_pdf(tmp_path / "b.pdf")]
    original = [path.read_bytes() for path in paths]
    layout = parse_layout(
        json.dumps(
            {
                "schema_version": "layout/1",
                "outputs": [{"pages": ["2:1", "2:2"]}, {"pages": ["1:1", "2:3", "1:1+copy"]}],
                "exclusions": [
                    {"page": "1:2", "reason": "excluded"},
                    {"page": "1:3", "reason": "excluded"},
                ],
            }
        ).encode()
    )
    plan = create_batch_plan(paths, layout)
    directory = tmp_path / "run"
    apply_batch_plan(plan, paths, directory)
    data = (directory / "features.json").read_bytes()
    report = report_adapter.validate_json(data)
    expected = {"kinds": ["language", "uri_base"], "unknown_entries": 2}
    assert report.inputs[0].catalog.model_dump(mode="json") == expected
    assert report.model_dump(mode="json")["catalog_losses"] == [
        {**expected, "input_index": 0, "output_file": "result-2.pdf"}
    ]
    assert report.matches_catalog_plan(plan)
    for word in (
        b"Private",
        b"confidential",
        b"synthetic-language",
        b"base.invalid",
        b"relative.pdf",
    ):
        assert word not in data
    for altered in ([], [{**expected, "input_index": 0, "output_file": "result-1.pdf"}]):
        value = json.loads(data)
        value["catalog_losses"] = altered
        assert not report_adapter.validate_json(json.dumps(value)).matches_catalog_plan(plan)
    for field, invalid in (
        ("input_index", 1),
        ("kinds", ["unrecognized"]),
        ("unknown_entries", 99),
    ):
        value = json.loads(data)
        value["catalog_losses"][0][field] = invalid
        with pytest.raises(ValidationError):
            report_adapter.validate_json(json.dumps(value))
    assert [path.read_bytes() for path in paths] == original
    with pikepdf.open(directory / "result-2.pdf") as pdf:
        assert "/URI" not in pdf.Root
        for index in (0, 2):
            assert str(pdf.pages[index].Annots[0].A.URI) == "relative.pdf"


@pytest.mark.parametrize(
    "setting", ["language", "page_mode", "page_layout", "viewer_preferences", "uri_base"]
)
def test_rotation_verification_checks_catalog_values(tmp_path, setting):
    from iceshelf_capture.errors import IsolationError
    from iceshelf_capture.feature_verification import verify_output
    from iceshelf_capture.worker_runner import inventory_snapshot_result

    def change(pdf):
        catalog(pdf)
        pdf.Root.PageMode = pikepdf.Name.UseOutlines
        pdf.Root.PageLayout = pikepdf.Name.TwoPageLeft
        pdf.Root.ViewerPreferences = pikepdf.Dictionary(HideToolbar=True)

    src = identity_pdf(tmp_path / "source.pdf", change=change)
    dst = tmp_path / "changed.pdf"
    with pikepdf.open(src) as pdf:
        if setting == "uri_base":
            pdf.Root.URI.Base = "https://another.invalid/"
        elif setting == "viewer_preferences":
            pdf.Root.ViewerPreferences.HideToolbar = False
        elif setting == "language":
            pdf.Root.Lang = "fr"
        elif setting == "page_mode":
            pdf.Root.PageMode = pikepdf.Name.UseNone
        else:
            pdf.Root.PageLayout = pikepdf.Name.SinglePage
        pdf.save(dst)
    observed = inventory_snapshot_result(src.read_bytes(), mode="strict")
    verified = inventory_snapshot_result(dst.read_bytes(), mode="strict", operation="verify")
    assert observed.features.catalog == verified.features.catalog
    mapping = tuple((0, page) for page in range(1, observed.inventory.source.page_count + 1))
    with pytest.raises(IsolationError, match="OUTPUT_INVALID"):
        verify_output(verified, [observed], mapping, rewrite_only=True)


def test_complex_viewer_preferences_can_be_reported_without_verifying_a_rotation(tmp_path):
    from iceshelf_capture.errors import IsolationError
    from iceshelf_capture.execution import apply_plan
    from iceshelf_capture.planning import create_plan

    def change(pdf):
        pdf.Root.ViewerPreferences = pikepdf.Dictionary(Other=pdf.make_stream(b"unread preference"))

    path = identity_pdf(tmp_path / "source.pdf", change=change)
    rotation = create_plan(path, ((1, 90),))
    with pytest.raises(IsolationError, match="OUTPUT_INVALID"):
        apply_plan(rotation, path, tmp_path / "rotation")
    assert not (tmp_path / "rotation" / "COMPLETE").exists()
    composition = create_plan(path, exclusions=())
    directory = tmp_path / "composition"
    apply_plan(composition, path, directory)
    report = report_adapter.validate_json((directory / "features.json").read_bytes())
    assert report.matches_catalog_plan(composition)
    assert report.catalog_losses[0].kinds == ("viewer_preferences",)
