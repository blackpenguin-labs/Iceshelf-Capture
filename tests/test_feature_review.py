"""Regressions for bounded feature-graph detection and cautious metadata claims."""

import pytest
from typer.testing import CliRunner

from iceshelf_capture import cli, limits
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.models import Plan, PlanV2
from iceshelf_capture.models_features import DocumentFeaturesV4
from iceshelf_capture.planning import create_plan, plan_from_inventory
from iceshelf_capture.worker_runner import inventory_snapshot_result
from tests.feature_helpers import make_feature_pdf
from tests.feature_review_helpers import review_pdf


def features_for(path):
    return inventory_snapshot_result(path.read_bytes(), mode=limits.DEFAULT_MODE).features


@pytest.mark.parametrize(
    "variant",
    [
        "signature_parent",
        "signature_empty_form",
        "signature_parent_value",
        "signature_widget_value",
        "signature_field_value",
        "signature_field_parent",
        "parent_cycle",
        "parent_deep",
        "annots_indirect",
    ],
)
def test_inherited_signatures_are_rejected(tmp_path, variant):
    path = review_pdf(tmp_path / "source.pdf", variant)
    features = features_for(path)
    assert features.signatures and features.acroform
    with pytest.raises(CaptureError, match="digital signature"):
        create_plan(path, ((1, 90),))


@pytest.mark.parametrize("variant", ["parent_plain", "annots_null"])
def test_unsigned_or_null_annotations(tmp_path, variant):
    features = features_for(review_pdf(tmp_path / "source.pdf", variant))
    assert not features.signatures
    assert features.acroform == (variant == "parent_plain")


@pytest.mark.parametrize(
    "variant",
    ["action_dict", "action_array", "action_nested", "action_deep", "action_many", "action_cycle"],
)
def test_next_actions_with_named_destinations_are_allowed(tmp_path, variant):
    path = review_pdf(tmp_path / "source.pdf", variant)
    assert features_for(path).named_destination_link_pages == (1,)
    assert create_plan(path, exclusions=()).schema_version == "plan/2"


@pytest.mark.parametrize("variant", ["action_array_dest", "action_plain_cycle"])
def test_next_actions_without_named_destinations(tmp_path, variant):
    assert (
        features_for(review_pdf(tmp_path / "source.pdf", variant)).named_destination_link_pages
        == ()
    )


@pytest.mark.parametrize("variant", ["oc_nested", "oc_form", "oc_image", "oc_deep", "oc_many"])
def test_nested_optional_content_is_gated(tmp_path, variant):
    path = review_pdf(tmp_path / "source.pdf", variant)
    assert features_for(path).optional_content
    with pytest.raises(CaptureError, match="optional content"):
        create_plan(path, exclusions=())


@pytest.mark.parametrize("variant", ["oc_plain_nested", "oc_cycle"])
def test_shared_or_cyclic_resources_without_optional_content(tmp_path, variant):
    assert not features_for(review_pdf(tmp_path / "source.pdf", variant)).optional_content


@pytest.mark.parametrize(
    "variant",
    [
        "xmp_ascii85",
        "xmp_two_filters",
        "xmp_corrupt_flate",
        "xmp_encoded_large",
        "xmp_decoded_large",
    ],
)
def test_undecidable_xmp_inspects_and_is_only_a_claim(tmp_path, variant):
    path = review_pdf(tmp_path / "source.pdf", variant)
    result = CliRunner().invoke(cli.app, ["inspect", str(path), "--features"])
    assert result.exit_code == 0, result.output
    features = DocumentFeaturesV4.model_validate_json(result.stdout)
    assert features.metadata and features.pdfa_claim
    assert create_plan(path, exclusions=()).schema_version == "plan/2"


def test_non_integer_metadata_length_is_an_undecidable_claim(tmp_path):
    import pikepdf

    from iceshelf_capture.native_features import detect

    path = review_pdf(tmp_path / "source.pdf", "xmp_bad_length")
    result = inventory_snapshot_result(path.read_bytes(), mode=limits.DEFAULT_MODE)
    with pikepdf.open(path) as pdf:
        # A saved invalid /Length may cause qpdf to discard the stream before detect.
        # Exercise the detector's type guard on a real stream without serializing it.
        pdf.Root.Metadata.stream_dict["/Length"] = pikepdf.Name.Invalid
        features = detect(pdf, result.inventory.source)
        assert features.pdfa_claim and features.metadata


def test_single_flate_filter_array_is_decidable(tmp_path):
    features = features_for(review_pdf(tmp_path / "source.pdf", "xmp_array_flate"))
    assert features.metadata and not features.pdfa_claim


def test_cli_missing_feature_evidence_is_an_explicit_error(tmp_path, monkeypatch):
    path = make_feature_pdf(tmp_path / "source.pdf")
    result = inventory_snapshot_result(path.read_bytes(), mode=limits.DEFAULT_MODE)
    monkeypatch.setattr(
        "iceshelf_capture.worker_runner.inventory_snapshot_result",
        lambda *a, **kw: result.model_copy(update={"features": None}),
    )
    response = CliRunner().invoke(cli.app, ["inspect", str(path), "--features"])
    assert response.exit_code == 1
    assert "WORKER_PROTOCOL" in response.output
    assert "AssertionError" not in response.output


@pytest.mark.parametrize("exclusions", [None, ()])
def test_empty_exclusions_uses_the_produced_plan_policy(tmp_path, exclusions):
    path = make_feature_pdf(tmp_path / "form.pdf", "widget")
    inventory = inventory_snapshot_result(path.read_bytes(), mode=limits.DEFAULT_MODE).inventory
    draft = plan_from_inventory(inventory, ((1, 90),), exclusions=exclusions)
    assert type(draft) is (Plan if exclusions is None else PlanV2)
    if exclusions is None:
        assert create_plan(path, ((1, 90),), exclusions=exclusions).schema_version == "plan/1"
    else:
        with pytest.raises(CaptureError, match="form fields"):
            create_plan(path, ((1, 90),), exclusions=exclusions)
