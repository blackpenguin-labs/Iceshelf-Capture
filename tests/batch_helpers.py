"""Distinct synthetic inputs and direct plan/3 construction (no compose dependency)."""

from pathlib import Path

import pikepdf

from iceshelf_capture.batch_planning import digest_batch_plan
from iceshelf_capture.models_batch import (
    ExcludeInstance,
    InputDocument,
    Occurrence,
    OutputDocument,
    PlanV3,
)
from iceshelf_capture.pdf_io import inspect_pdf


def make_input(path: Path, label: str, count: int = 2) -> Path:
    with pikepdf.Pdf.new() as pdf:
        font = pdf.make_indirect(
            pikepdf.Dictionary(
                Type=pikepdf.Name.Font,
                Subtype=pikepdf.Name.Type1,
                BaseFont=pikepdf.Name.Helvetica,
            )
        )
        for number in range(1, count + 1):
            page = pdf.add_blank_page(page_size=(300, 400))
            page.obj.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))
            page.obj.Contents = pdf.make_stream(
                f"BT /F1 20 Tf 25 340 Td (BATCH {label} PAGE {number}) Tj ET".encode()
            )
        pdf.save(path, deterministic_id=True)
    return path


def make_plan(paths, outputs, exclusions=()):
    """outputs: lists of (input number, page number, delta, copy)."""
    plan = PlanV3(
        inputs=tuple(
            InputDocument(input_id=f"input-{k}", source=inspect_pdf(path).source)
            for k, path in enumerate(paths, 1)
        ),
        outputs=tuple(
            OutputDocument(
                output_id=f"output-{j}",
                file_name=f"result-{j}.pdf",
                pages=tuple(
                    Occurrence(
                        occurrence_id=f"output-{j}:page:{n}",
                        output_page_number=n,
                        source_page_id=f"input-{k}:page:{page}",
                        delta_clockwise=delta,
                        is_copy=copy,
                    )
                    for n, (k, page, delta, copy) in enumerate(pages, 1)
                ),
            )
            for j, pages in enumerate(outputs, 1)
        ),
        exclusions=tuple(
            ExcludeInstance(source_page_id=f"input-{k}:page:{page}", reason=reason)
            for k, page, reason in exclusions
        ),
        plan_digest="0" * 64,
    )
    return plan.model_copy(update={"plan_digest": digest_batch_plan(plan)})
