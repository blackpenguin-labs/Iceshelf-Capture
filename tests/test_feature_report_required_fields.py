"""A feature-report/5 is accepted without input fields that the writer always emits.

`inputs[i]` fields such as `javascript` default to False when missing
(src/iceshelf_capture/models_features.py:15-36, :69), although the writer always emits them.
A truncated or hand-edited report therefore validates and silently states "no JavaScript"
instead of being rejected as invalid, while a missing `catalog` is rejected.
"""

import json

import pytest

from iceshelf_capture.feature_status import report_adapter
from iceshelf_capture.models_features import DocumentFeaturesV4
from tests.support_matrix_helpers import identity_pdf, prepare


@pytest.fixture(scope="module")
def report(tmp_path_factory):
    root = tmp_path_factory.mktemp("report")
    run = root / "out"
    prepare("reorder", [identity_pdf(root / "in.pdf")]).apply(run)
    data = json.loads((run / "features.json").read_text())
    assert data["schema_version"] == "feature-report/5"
    assert "javascript" in data["inputs"][0]
    return data


def _validates(report, drop):
    data = json.loads(json.dumps(report))
    if drop:
        data["inputs"][0].pop(drop)
    try:
        report_adapter.validate_json(json.dumps(data))
    except ValueError:  # pydantic ValidationError is a ValueError
        return False
    return True


def test_control_the_unchanged_report_validates(report):
    assert _validates(report, None)


def test_the_writer_emits_every_field(report):
    assert set(report["inputs"][0]) == set(DocumentFeaturesV4.model_fields)


def test_control_a_missing_catalog_field_is_rejected(report):
    assert not _validates(report, "catalog")


@pytest.mark.parametrize("field", sorted(DocumentFeaturesV4.model_fields))
def test_a_missing_writer_field_is_rejected(report, field):
    assert not _validates(report, field), (
        f"feature-report/5 with inputs[0] lacking {field!r} validated "
        f"(defaulted to {report['inputs'][0][field]!r} by the model)"
    )
