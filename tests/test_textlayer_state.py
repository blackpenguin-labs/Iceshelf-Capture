"""Incoming scanner graphics/text state and independent placement regressions."""

import io
import json

import pikepdf
import pypdfium2 as pdfium
import pytest
from test_textlayer import independent, layer_profile, layer_run  # noqa: F401

from iceshelf_capture import limits
from iceshelf_capture.batch_compose import create_batch_plan
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.cli_textlayer import summary
from iceshelf_capture.errors import CaptureError, IsolationError
from iceshelf_capture.models_batch import Layout, LayoutOutput
from iceshelf_capture.native_textlayer_state import balanced, placement_error
from iceshelf_capture.publication import sha256
from iceshelf_capture.textlayer_execution import apply_textlayer_plan
from iceshelf_capture.textlayer_planning import create_textlayer_plan, digest_plan
from iceshelf_capture.worker_protocol import WorkerRequest
from iceshelf_capture.worker_runner import run_worker, staged_batch_job

pytestmark = pytest.mark.tessdata


def test_scanner_state_isolated_and_unbalanced_pages_skipped(request, tmp_path):
    _, scan, _, observation, _, _, _ = request.getfixturevalue("layer_run")
    source = tmp_path / "states.pdf"
    with pikepdf.open(scan) as original, pikepdf.Pdf.new() as pdf:
        raw = original.pages[0].obj.Contents.read_bytes()
        # Unbalanced cm (not q/Q), leftover clip, leftover text-state operators,
        # then three unsafe programs. Original stream bytes must remain intact.
        cm = raw.removeprefix(b"q ").removesuffix(b" Q")
        programs = [
            cm,
            raw + b" 0 0 1 1 re W n",
            raw + b" BT 9 Tc 11 Tw 12 Ts 20 TL ET",
            raw + b" Q",
            raw + b" q",
            raw + b" BT",
        ]
        for content in programs:
            pdf.pages.append(original.pages[0])
            pdf.pages[-1].obj.Contents = pdf.make_stream(content)
        pdf.save(source)
    digest = sha256(source.read_bytes())
    baseline = json.loads(observation.read_text())
    records = []
    for number in range(1, len(programs) + 1):
        for item in baseline["observations"]:
            record = dict(
                item, source_sha256=digest, source_page_id=f"sha256:{digest}:page:{number}"
            )
            records.append(record)
    baseline.update(
        source_sha256=digest, pages=list(range(1, len(programs) + 1)), observations=records
    )
    observed = tmp_path / "observations.json"
    observed.write_text(json.dumps(baseline))
    run = tmp_path / "run"
    layout = Layout(
        schema_version="layout/1",
        outputs=(LayoutOutput(pages=tuple(f"1:{i}" for i in range(1, 7))),),
    )
    apply_batch_plan(create_batch_plan([source], layout), [source], run)
    plan = create_textlayer_plan(run, [observed], profiles=(layer_profile(),))
    pages = plan.outputs[0].pages
    assert [p.reason for p in pages] == ["ocr"] * 3 + ["unbalanced_graphics_state"] * 3
    assert summary(plan.outputs)["skip:unbalanced_graphics_state"] == 3
    # A recomputed digest cannot forge eligibility or bypass the worker inventory.
    forged_page = pages[3].model_copy(
        update={
            "decision": "add",
            "reason": "ocr",
            "lines": pages[0].lines,
            "line_count": pages[0].line_count,
            "stream_sha256": pages[0].stream_sha256,
        }
    )
    forged_output = plan.outputs[0].model_copy(
        update={"pages": (*pages[:3], forged_page, *pages[4:])}
    )
    forged = plan.model_copy(update={"outputs": (forged_output,)})
    forged = forged.model_copy(update={"plan_digest": digest_plan(forged)})
    with pytest.raises(CaptureError, match="stale"):
        apply_textlayer_plan(forged, run, [observed], tmp_path / "forged")
    assert not (tmp_path / "forged").exists()
    target = tmp_path / "layer"
    apply_textlayer_plan(plan, run, [observed], target)
    assert all(
        row["identical"] for row in independent(run / "result-1.pdf", target / "searchable-1.pdf")
    )
    with pdfium.PdfDocument(target / "searchable-1.pdf") as doc:
        for index in range(3):
            page = doc[index]
            text = page.get_textpage()
            try:
                assert placement_error(text, pages[index]) <= 2
            finally:
                text.close()
                page.close()
    with pikepdf.open(target / "searchable-1.pdf") as pdf:
        assert pdf.pages[0].obj.Contents[0].read_bytes() == b"q\n"
        assert pdf.pages[0].obj.Contents[1].read_bytes() == programs[0]


def test_placement_rejects_shift_even_with_same_text(request):
    _, _, _, _, plan, target, _ = request.getfixturevalue("layer_run")
    # Independent check, not the exact-program/hash checks: text still extracts.
    with pikepdf.open(target / "searchable-1.pdf") as pdf:
        streams = pdf.pages[0].obj.Contents
        streams[-1].write(streams[-1].read_bytes().replace(b"Q\n", b"Q\n1 0 0 1 40 0 cm\n", 1))
        data = io.BytesIO()
        pdf.save(data)
    with pdfium.PdfDocument(data.getvalue()) as doc:
        page = doc[0]
        text = page.get_textpage()
        try:
            assert plan.outputs[0].pages[0].lines[0].text in text.get_text_bounded()
            with pytest.raises(IsolationError, match="OUTPUT_INVALID"):
                placement_error(text, plan.outputs[0].pages[0])
        finally:
            text.close()
            page.close()


def test_moved_prefix_rejected_by_fresh_worker(request):
    _, _, run, _, plan, target, _ = request.getfixturevalue("layer_run")
    with pikepdf.open(target / "searchable-1.pdf") as pdf:
        pdf.pages[0].obj.Contents[0].write(b"1 0 0 1 40 0 cm\n")
        data = io.BytesIO()
        pdf.save(data)
    with staged_batch_job(((run / "result-1.pdf").read_bytes(), data.getvalue()), 0) as (paths, _):
        with pytest.raises(IsolationError, match="OUTPUT_INVALID"):
            run_worker(
                WorkerRequest(
                    operation="textlayer_verify",
                    input_path=str(paths[0]),
                    input_paths=tuple(map(str, paths)),
                    layer_output=plan.outputs[0],
                    font_sha256=plan.font_sha256,
                ),
                mode=limits.DEFAULT_MODE,
                limits=limits.DEFAULT_LIMITS,
            )


def test_state_parser_handles_inline_images_and_concatenation():
    with pikepdf.Pdf.new() as pdf:
        page = pdf.add_blank_page()
        page.obj.Contents = pikepdf.Array(
            [pdf.make_stream(b"q\nBI /W 1 /H 1 /BPC 8 /CS /G ID Q EI\n"), pdf.make_stream(b"Q\n")]
        )
        assert balanced(page)  # The inline image byte Q is not an operator.
        page.obj.Contents[1].write(b"Q Q")
        assert not balanced(page)
