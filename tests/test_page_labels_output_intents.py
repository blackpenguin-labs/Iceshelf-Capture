"""Characterize catalog labels and intents through public inspect and apply paths (#19)."""

import json

import pikepdf
import pytest
from pikepdf import Array, Dictionary, Name, String
from typer.testing import CliRunner

from iceshelf_capture.batch_compose import create_batch_plan, parse_layout
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.cli import app
from iceshelf_capture.execution import apply_plan
from iceshelf_capture.models_features import DocumentFeaturesV4, FeatureReportV5
from iceshelf_capture.pdf_io import inspect_pdf
from iceshelf_capture.planning import create_plan
from iceshelf_capture.publication import canonical_json
from iceshelf_capture.status import run_status
from iceshelf_capture.worker_runner import inventory_snapshot_result

FEATURES = {"page_labels": "/PageLabels", "output_intents": "/OutputIntents"}


def inventory(path):
    return inventory_snapshot_result(path.read_bytes(), mode="limits-only")


def report_at(output):
    data = (output / "features.json").read_bytes()
    report = FeatureReportV5.model_validate_json(data)
    assert data == canonical_json(report.model_dump(mode="json")) + b"\n"
    return report


def catalog_pdf(path, marker="A", features=tuple(FEATURES)):
    """Populate real catalog structures, not just empty presence-detection sentinels."""
    with pikepdf.Pdf.new() as pdf:
        for number in range(1, 4):
            pdf.add_blank_page(page_size=(200 + 10 * (marker == "B") + number, 300))
        if "page_labels" in features:
            pdf.Root.PageLabels = pdf.make_indirect(
                Dictionary(
                    Nums=Array(
                        [
                            0,
                            Dictionary(S=Name.r, P=String(f"{marker}-front-")),
                            2,
                            Dictionary(S=Name.D, P=String(f"{marker}-body-"), St=7),
                        ]
                    )
                )
            )
        if "output_intents" in features:
            # Synthetic profile payload: this tests byte preservation, not ICC/PDF-A validity.
            profile = pdf.make_stream(f"synthetic ICC profile {marker}".encode())
            profile.N = 3
            profile.Alternate = Name.DeviceRGB
            pdf.Root.OutputIntents = Array(
                [
                    pdf.make_indirect(
                        Dictionary(
                            Type=Name.OutputIntent,
                            S=Name.GTS_PDFA1,
                            OutputConditionIdentifier=String(f"condition-{marker}"),
                            OutputCondition=String(f"synthetic-{marker}"),
                            RegistryName=String("https://example.test/registry"),
                            Info=String(f"intent-{marker}"),
                            DestOutputProfile=profile,
                        )
                    )
                ]
            )
        pdf.save(path, compress_streams=False)
    return path


def object_value(obj):
    """Compare object values independently of object IDs and stream encoding."""
    if isinstance(obj, pikepdf.Stream):
        return (
            "stream",
            obj.read_bytes(),
            {
                key: object_value(value)
                for key, value in obj.items()
                if key not in {"/Length", "/Filter", "/DecodeParms"}
            },
        )
    if isinstance(obj, pikepdf.Dictionary):
        return {key: object_value(value) for key, value in obj.items()}
    if isinstance(obj, pikepdf.Array):
        return tuple(object_value(value) for value in obj)
    if isinstance(obj, pikepdf.String):
        return bytes(obj)
    if isinstance(obj, pikepdf.Name):
        return str(obj)
    return obj


def catalog_values(path):
    with pikepdf.open(path) as pdf:
        return {feature: object_value(pdf.Root[key]) for feature, key in FEATURES.items()}


def assert_manifest_has_no_feature_report(output):
    # The loss warning lives in features.json, not in any manifest field.
    manifest = json.loads((output / "manifest.json").read_bytes())
    assert not {"features", "removed", "warnings", "feature_report"} & manifest.keys()
    text = json.dumps(manifest)
    assert all(feature not in text and key not in text for feature, key in FEATURES.items())
    assert "features.json" not in text


@pytest.mark.parametrize("feature", FEATURES)
def test_inspect_reports_catalog_presence_separately_from_inventory(tmp_path, feature):
    source = catalog_pdf(tmp_path / "source.pdf", features=(feature,))
    original = source.read_bytes()
    snapshot = inventory(source)
    assert snapshot.inventory == inspect_pdf(source)
    assert snapshot.inventory.schema_version == "inventory/1"
    assert snapshot.features.schema_version == "features/4"
    assert snapshot.features.source == snapshot.inventory.source
    assert {name for name in FEATURES if getattr(snapshot.features, name)} == {feature}
    runner = CliRunner()
    plain = runner.invoke(app, ["inspect", str(source), "--json"])
    assert plain.exit_code == 0, plain.output
    assert json.loads(plain.stdout) == snapshot.inventory.model_dump(mode="json")
    assert all(name not in plain.stdout for name in FEATURES)
    for flags in (["--features"], ["--features", "--json"]):
        result = runner.invoke(app, ["inspect", str(source), *flags])
        assert result.exit_code == 0, result.output
        assert DocumentFeaturesV4.model_validate_json(result.stdout) == snapshot.features
    assert source.read_bytes() == original


def test_plan1_preserves_label_structure_and_intent_profile_bytes(tmp_path):
    source = catalog_pdf(tmp_path / "source.pdf")
    original = source.read_bytes()
    before = catalog_values(source)
    output = tmp_path / "run"
    plan = create_plan(source, ((2, 90),))
    assert plan.schema_version == "plan/1"
    apply_plan(plan, source, output)
    assert catalog_values(output / "result.pdf") == before
    with pikepdf.open(output / "result.pdf") as pdf:
        assert len(pdf.pages) == 3
        assert pdf.pages[1].obj.Rotate == 90
    report = report_at(output)
    assert report.inputs == (inventory(source).features,)
    assert report.plan_digest == plan.plan_digest
    assert report.removed == ()
    assert_manifest_has_no_feature_report(output)
    assert run_status(output).state == "complete"
    assert source.read_bytes() == original


@pytest.mark.parametrize(
    ("version", "operation"),
    [(2, "reorder_exclude")]
    + [
        (version, operation)
        for version in (3, 4)
        for operation in ("reorder_exclude", "split", "merge")
    ],
)
def test_composition_removes_catalog_features_with_per_input_output_warning(
    tmp_path, version, operation
):
    sources = [catalog_pdf(tmp_path / "first.pdf")]
    if operation == "merge":
        sources.append(catalog_pdf(tmp_path / "second.pdf", "B"))
        first, second = (catalog_values(source) for source in sources)
        assert all(first[feature] != second[feature] for feature in FEATURES)
    originals = [source.read_bytes() for source in sources]
    output = tmp_path / "run"
    if version == 2:
        plan = create_plan(sources[0], order=(2, 1), exclusions=((3, "omit body"),))
        apply_plan(plan, sources[0], output)
        names = ["result.pdf"]
        widths = [[202, 201]]
    else:
        pages = {
            "reorder_exclude": [["1:2", "1:1"]],
            "split": [["1:3"], ["1:2", "1:1"]],
            "merge": [["1:3", "2:1", "1:1", "2:3", "1:2", "2:2"]],
        }[operation]
        layout = {
            "schema_version": f"layout/{version - 2}",
            "outputs": [{"pages": refs} for refs in pages],
        }
        if operation == "reorder_exclude":
            layout["exclusions"] = [{"page": "1:3", "reason": "omit body"}]
        plan = create_batch_plan(sources, parse_layout(json.dumps(layout).encode()))
        apply_batch_plan(plan, sources, output)
        names = [item.file_name for item in plan.outputs]
        widths = {
            "reorder_exclude": [[202, 201]],
            "split": [[203], [202, 201]],
            "merge": [[203, 211, 201, 213, 202, 212]],
        }[operation]
    assert plan.schema_version == f"plan/{version}"
    for name, expected_widths in zip(names, widths, strict=True):
        with pikepdf.open(output / name) as pdf:
            assert [page.obj.MediaBox[2] for page in pdf.pages] == expected_widths
            # No stale index-2 label range remains after exclusion or a one-page split.
            assert all(key not in pdf.Root for key in FEATURES.values())
        assert all(not getattr(inventory(output / name).features, feature) for feature in FEATURES)
    report = report_at(output)
    assert report.schema_version == "feature-report/5"
    assert report.plan_digest == plan.plan_digest
    assert report.inputs == tuple(inventory(source).features for source in sources)
    assert {(r.output_file, r.input_index, r.feature, r.output_pages) for r in report.removed} == {
        (name, input_index, feature, ())
        for name in names
        for input_index in range(len(sources))
        for feature in FEATURES
    }
    assert len(report.removed) == len(names) * len(sources) * len(FEATURES)
    assert_manifest_has_no_feature_report(output)
    status = run_status(output)
    assert status.state == "complete"
    assert "features.json" in status.published
    assert [source.read_bytes() for source in sources] == originals
