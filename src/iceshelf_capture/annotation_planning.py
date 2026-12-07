"""Fail closed on incomplete evidence and references outside one composition output."""

from iceshelf_capture.errors import CaptureError, IsolationError


def require_annotation_evidence(result):
    evidence = result.annotation_references
    count = result.inventory.source.page_count
    if (
        evidence is None
        or len(evidence) != count
        or any(not 1 <= page <= count for refs in evidence for ref in refs for page in ref.pages)
    ):
        raise IsolationError("WORKER_PROTOCOL")


def plan_annotations(inputs, mapping, output="result.pdf"):
    for result in inputs:
        require_annotation_evidence(result)
    kept = set(mapping)
    for output_page, (i, n) in enumerate(mapping, 1):
        for ref in inputs[i].annotation_references[n - 1]:
            missing = tuple(page for page in ref.pages if (i, page) not in kept)
            if ref.unsupported or missing:
                detail = (
                    "unsupported target" if ref.unsupported else f"requires input page(s) {missing}"
                )
                raise CaptureError(
                    f"Input {i + 1} page {n}, output {output} page {output_page}: "
                    f"{ref.kind} {detail} in the same output.",
                    code="UNSUPPORTED_FEATURE",
                )


def plan_batch_annotations(inputs, resolved):
    for number, pages in enumerate(resolved, 1):
        plan_annotations(
            inputs,
            tuple((p.input_index, p.source.page_number) for p in pages),
            f"result-{number}.pdf",
        )
