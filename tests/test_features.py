"""Feature detection and its separate CLI/wire contracts."""

import json

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from iceshelf_capture import limits
from iceshelf_capture.cli import app
from iceshelf_capture.core import inspect_features, inspect_pdf
from iceshelf_capture.errors import IsolationError
from iceshelf_capture.models_features import DocumentFeaturesV4
from iceshelf_capture.native_features import _pdfa_claim_in_xmp
from iceshelf_capture.worker_protocol import WorkerSuccess
from iceshelf_capture.worker_runner import inventory_snapshot_result
from tests.feature_helpers import make_feature_pdf

CASES = [
    ("signatures", {"signatures", "acroform"}),
    ("sigflags", {"signatures"}),
    ("perms", {"signatures"}),
    ("sigwidget", {"signatures", "acroform"}),
    ("acroform", {"acroform"}),
    ("widget", {"acroform"}),
    ("deep_fields", {"signatures", "acroform"}),
    ("many_fields", {"signatures", "acroform"}),
    ("cyclic_fields", {"signatures", "acroform"}),
    ("xfa", {"xfa"}),
    ("structure_tree", {"structure_tree"}),
    ("marked", {"structure_tree"}),
    ("optional_content", {"optional_content"}),
    ("properties", {"optional_content"}),
    ("xobject_properties", {"optional_content"}),
    ("annotation_oc", {"optional_content"}),
    ("embedded_files", {"embedded_files"}),
    ("af", {"embedded_files"}),
    ("javascript", {"javascript"}),
    ("open_js", {"javascript", "open_action"}),
    ("aa_js", {"javascript"}),
    ("open_action", {"open_action"}),
    ("outlines", {"outlines"}),
    ("empty_outlines", set()),
    ("named_destinations", {"named_destinations"}),
    ("legacy_dests", {"named_destinations"}),
    ("page_labels", {"page_labels"}),
    ("output_intents", {"output_intents"}),
    ("empty_output_intents", set()),
    ("portfolio", {"portfolio"}),
    ("pdfa_attribute", {"pdfa_claim", "metadata"}),
    ("pdfa_element", {"pdfa_claim", "metadata"}),
    ("pdfa_alt_attribute", {"pdfa_claim", "metadata"}),
    ("pdfa_alt_element", {"pdfa_claim", "metadata"}),
    ("pdfa_default_ns", {"pdfa_claim", "metadata"}),
    ("metadata", {"metadata"}),
    ("info", {"metadata"}),
    ("plain", set()),
]


@pytest.mark.parametrize(("variant", "expected"), CASES)
def test_feature_detection(tmp_path, variant, expected):
    path = make_feature_pdf(tmp_path / "source.pdf", variant)
    result = inventory_snapshot_result(path.read_bytes(), mode="limits-only")
    features = result.features
    assert features.source == result.inventory.source
    assert {key for key, value in features.model_dump().items() if value is True} == expected
    assert features.named_destination_link_pages == features.page_action_pages == ()


@pytest.mark.parametrize("kind", ["dest", "goto"])
@pytest.mark.parametrize("target", ["array", "name", "string"])
def test_link_targets(tmp_path, kind, target):
    path = make_feature_pdf(tmp_path / "source.pdf", f"link_{kind}_{target}", "page_action")
    features = inventory_snapshot_result(path.read_bytes(), mode="limits-only").features
    assert features.named_destination_link_pages == (() if target == "array" else (1,))
    assert features.page_action_pages == (1,)


def test_inspect_serialization(tmp_path):
    path = make_feature_pdf(tmp_path / "source.pdf", "acroform")
    runner = CliRunner()
    original = runner.invoke(app, ["inspect", str(path), "--json"])
    assert original.exit_code == 0, original.output
    inventory = inspect_pdf(path)
    assert (
        original.stdout
        == json.dumps(
            inventory.model_dump(mode="json"), ensure_ascii=False, indent=2, allow_nan=False
        )
        + "\n"
    )
    observed = inspect_features(path)
    assert isinstance(observed, DocumentFeaturesV4)
    for flags in (["--features"], ["--features", "--json"]):
        result = runner.invoke(app, ["inspect", str(path), *flags])
        assert result.exit_code == 0, result.output
        features = DocumentFeaturesV4.model_validate_json(result.stdout)
        assert features == observed and features.acroform
        assert features.source == inventory.source


def test_worker_feature_source_mismatch(tmp_path, monkeypatch):
    from iceshelf_capture import worker_runner

    path = make_feature_pdf(tmp_path / "source.pdf")
    data = path.read_bytes()
    result = inventory_snapshot_result(data, mode="limits-only")
    different = result.features.model_copy(
        update={"source": result.inventory.source.model_copy(update={"sha256": "0" * 64})}
    )
    monkeypatch.setattr(
        worker_runner,
        "run_worker",
        lambda *args, **kwargs: WorkerSuccess(
            result=result.inventory, page_digests=result.page_digests, features=different
        ),
    )
    with pytest.raises(IsolationError) as exc:
        inspect_features(path, isolation="limits-only")
    assert exc.value.code == "WORKER_PROTOCOL"


def test_missing_features_fail_closed(tmp_path, monkeypatch):
    from iceshelf_capture import worker_runner

    path = make_feature_pdf(tmp_path / "source.pdf")
    result = inventory_snapshot_result(path.read_bytes(), mode="limits-only")
    monkeypatch.setattr(
        worker_runner,
        "run_worker",
        lambda *args, **kwargs: WorkerSuccess(
            result=result.inventory, page_digests=result.page_digests
        ),
    )
    with pytest.raises(IsolationError, match="WORKER_PROTOCOL"):
        inspect_features(path, isolation="limits-only")


@pytest.mark.parametrize(
    "variant",
    ["pdfa_element", "pdfa_attribute", "pdfa_alt_element", "pdfa_alt_attribute", "pdfa_default_ns"],
)
def test_pdfa_namespace_forms(tmp_path, variant):
    path = make_feature_pdf(tmp_path / "source.pdf", variant)
    features = inventory_snapshot_result(path.read_bytes(), mode=limits.DEFAULT_MODE).features
    assert features.metadata and features.pdfa_claim


@pytest.mark.parametrize(
    "variant",
    [
        "large_xmp",
        "pdfa_inflated_xmp",
        "pdfa_deep_xml",
        "pdfa_many_nodes",
        "pdfa_malformed_xml",
        "pdfa_entity",
        "pdfa_external_entity",
        "pdfa_namespace_expansion",
    ],
)
def test_pdfa_undecidable(tmp_path, variant):
    path = make_feature_pdf(tmp_path / "source.pdf", variant)
    features = inventory_snapshot_result(path.read_bytes(), mode=limits.DEFAULT_MODE).features
    assert features.metadata and features.pdfa_claim


@pytest.mark.parametrize(
    "variant", ["metadata", "pdfa_wrong_ns_element", "pdfa_wrong_ns_attribute"]
)
def test_pdfa_nonclaim_control(tmp_path, variant):
    path = make_feature_pdf(tmp_path / "source.pdf", variant)
    features = inventory_snapshot_result(path.read_bytes(), mode=limits.DEFAULT_MODE).features
    assert features.metadata and not features.pdfa_claim


def test_pdfa_depth_limit_undecidable():
    # Depth 32 stays decidable; depth 33 exceeds the cap and claims.
    assert not _pdfa_claim_in_xmp(b"<d>" * 32 + b"</d>" * 32)
    assert _pdfa_claim_in_xmp(b"<d>" * 33 + b"</d>" * 33)


def test_pdfa_node_limit_undecidable():
    # Elements plus attributes count as nodes; 4096 stays decidable, 4097 claims.
    assert not _pdfa_claim_in_xmp(b"<r>" + b"<e/>" * 4095 + b"</r>")
    assert _pdfa_claim_in_xmp(b"<r>" + b"<e/>" * 4096 + b"</r>")


def test_pdfa_node_limit_reached_through_attributes():
    # One element whose attributes alone reach or exceed the node cap claims.
    assert not _pdfa_claim_in_xmp(b"<r " + b" ".join(b'a%d=""' % i for i in range(4095)) + b"/>")
    assert _pdfa_claim_in_xmp(b"<r " + b" ".join(b'a%d=""' % i for i in range(4096)) + b"/>")


def test_pdfa_unknown_encoding_undecidable():
    assert _pdfa_claim_in_xmp(b'<?xml version="1.0" encoding="bogus-enc"?><a/>')


def test_metadata_inflation_is_bounded(tmp_path):
    path = make_feature_pdf(tmp_path / "source.pdf", "large_xmp")
    features = inventory_snapshot_result(path.read_bytes(), mode=limits.DEFAULT_MODE).features
    assert features.metadata and features.pdfa_claim


@pytest.mark.parametrize("pages", [(1, 1), (2, 1), (0,), (2,), tuple(range(1, 5002))])
def test_feature_page_constraints(tmp_path, pages):
    path = make_feature_pdf(tmp_path / "source.pdf")
    features = inventory_snapshot_result(path.read_bytes(), mode="limits-only").features
    with pytest.raises(ValidationError):
        DocumentFeaturesV4.model_validate(
            {**features.model_dump(), "named_destination_link_pages": pages}
        )


def test_verification_inventory_returns_feature_and_geometry_evidence(tmp_path):
    data = make_feature_pdf(tmp_path / "source.pdf").read_bytes()
    result = inventory_snapshot_result(data, mode=limits.DEFAULT_MODE, operation="verify")
    assert result.features.source == result.inventory.source
    assert len(result.geometry) == len(result.page_links) == 1
    assert len(result.page_digests) == result.inventory.source.page_count == 1
