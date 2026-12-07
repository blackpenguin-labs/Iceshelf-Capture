"""Read-only integrity binding for the separately journaled feature report."""

from typing import Annotated

from pydantic import Field, TypeAdapter

from iceshelf_capture.artifact_store import _read
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.models_features import (
    FeatureReport,
    FeatureReportV1,
    FeatureReportV2,
    FeatureReportV3,
    FeatureReportV5,
)
from iceshelf_capture.publication import sha256

report_adapter = TypeAdapter(
    Annotated[
        FeatureReportV1 | FeatureReportV2 | FeatureReportV3 | FeatureReport | FeatureReportV5,
        Field(discriminator="schema_version"),
    ]
)


def report_evidence(output_dir, plan, journal, outputs):
    declared = journal is not None and "features.json" in journal.started.artifacts
    path = output_dir / "features.json"
    if not declared and not path.exists() and not path.is_symlink():
        return {}  # Historical completed runs predate the sidecar.
    if plan.schema_version.startswith("textlayer-") or journal is None or not declared:
        raise CaptureError("Feature report lacks journal evidence.", code="RUN_BLOCKED")
    data = _read(path, 8 * 1024 * 1024)
    report = report_adapter.validate_json(data)
    sources = (
        tuple(item.source for item in plan.inputs) if hasattr(plan, "inputs") else (plan.source,)
    )
    if (
        report.plan_digest != plan.plan_digest
        or tuple(item.source for item in report.inputs) != sources
        or any(item.output_file not in outputs for item in report.removed)
        or (isinstance(report, FeatureReportV5) and not report.matches_catalog_plan(plan))
    ):
        raise CaptureError("Feature report disagrees with the run plan.", code="RUN_BLOCKED")
    return {"features.json": sha256(data)}
