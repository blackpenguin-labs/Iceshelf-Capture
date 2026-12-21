"""Pure comparison of the manifest fields fixed by an organization plan."""

from iceshelf_capture.errors import CaptureError
from iceshelf_capture.models import Plan, PlanV2
from iceshelf_capture.models_batch import BatchPlan, PlanV3, PlanV4, PlanV5, PlanV6

OrganizationPlan = Plan | PlanV2 | BatchPlan


def _exclusions(plan):
    return [
        {"source_page_id": item.source_page_id, "reason": item.reason} for item in plan.exclusions
    ]


def expected_provenance(plan: OrganizationPlan) -> dict:
    """Return only schema-guaranteed, plan-derived manifest fields, in contract order.

    Observed rotations, source page numbers, deskew geometry and stream hashes are
    deliberately absent: status does not inventory or parse PDFs.
    """
    expected = {"schema_version": plan.schema_version.replace("plan/", "manifest/")}
    if isinstance(plan, PlanV3):
        input_ids = {item.input_id: item.input_id for item in plan.inputs}
        outputs = []
        for output in plan.outputs:
            pages = []
            for occurrence in output.pages:
                page = occurrence.model_dump(
                    mode="json",
                    include={
                        "occurrence_id",
                        "output_page_number",
                        "source_page_id",
                        "delta_clockwise",
                        "is_copy",
                    },
                )
                page["input_id"] = input_ids.get(occurrence.source_page_id.partition(":page:")[0])
                if isinstance(plan, PlanV4):
                    record = None
                    if occurrence.deskew_degrees:
                        record = {"degrees": occurrence.deskew_degrees}
                        if isinstance(plan, PlanV5 | PlanV6):
                            record["scale"] = occurrence.deskew_scale
                    page["deskew"] = record
                pages.append(page)
            outputs.append(
                {
                    "output_id": output.output_id,
                    "file_name": output.file_name,
                    "page_count": len(output.pages),
                    "pages": pages,
                }
            )
        expected.update(
            inputs=[item.model_dump(mode="json") for item in plan.inputs],
            outputs=outputs,
            excluded=[
                {**item, "input_id": input_ids.get(item["source_page_id"].partition(":page:")[0])}
                for item in _exclusions(plan)
            ],
        )
    else:
        operations = plan.operations if isinstance(plan, Plan) else plan.rotations
        rotations = {item.source_page_id: item.delta_clockwise for item in operations}
        expected.update(
            source=plan.source.model_dump(mode="json"),
            output_file="result.pdf",
            pages=[
                {
                    **item.model_dump(mode="json"),
                    "delta_clockwise": rotations.get(item.source_page_id, 0),
                }
                for item in plan.output_mapping
            ],
        )
        if isinstance(plan, PlanV2):
            expected["excluded"] = _exclusions(plan)
    return expected


def _matches(expected, actual) -> bool:
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(
            key in actual and _matches(value, actual[key]) for key, value in expected.items()
        )
    if isinstance(expected, list):
        return (
            isinstance(actual, list)
            and len(expected) == len(actual)
            and all(_matches(left, right) for left, right in zip(expected, actual, strict=True))
        )
    return expected == actual


def verify_provenance(plan: OrganizationPlan, manifest) -> None:
    """Reject disagreement without requiring fields absent from historical schemas."""
    if not _matches(expected_provenance(plan), manifest.model_dump(mode="json")):
        raise CaptureError("Manifest provenance disagrees with its plan.", code="RUN_BLOCKED")
