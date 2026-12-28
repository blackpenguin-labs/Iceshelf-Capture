"""Mixed real hybrid/native pages, annotation/resource preservation and geometry."""

import io
import json

import pikepdf
import pytest
from test_textlayer import independent, layer_run  # noqa: F401

from corpus.testpack import build
from iceshelf_capture import limits
from iceshelf_capture.batch_compose import create_batch_plan
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.errors import IsolationError
from iceshelf_capture.models_batch import Layout, LayoutOutput
from iceshelf_capture.models_recognition import OCRRules, RecognitionProfile
from iceshelf_capture.recognition import recognize_pdf
from iceshelf_capture.textlayer_execution import apply_textlayer_plan
from iceshelf_capture.textlayer_planning import create_textlayer_plan
from iceshelf_capture.worker_protocol import WorkerRequest
from iceshelf_capture.worker_runner import run_worker, staged_batch_job

pytestmark = pytest.mark.tessdata


def test_mixed_hybrid_incomplete_and_annotations(request, tmp_path):
    _, source, _, _, _, _, _ = request.getfixturevalue("layer_run")
    native, _ = build()
    path = tmp_path / "mixed.pdf"
    with pikepdf.open(source) as scan, pikepdf.open(io.BytesIO(native)) as text:
        with pikepdf.Pdf.new() as pdf:
            pdf.pages.append(scan.pages[0])
            pdf.pages.append(scan.pages[0])
            pdf.pages[-1].add_overlay(text.pages[4])
            pdf.pages.append(text.pages[4])
            pdf.pages.append(scan.pages[0])
            page = pdf.pages[0]
            note = pdf.make_indirect(
                pikepdf.Dictionary(
                    Type=pikepdf.Name.Annot,
                    Subtype=pikepdf.Name.Text,
                    Rect=[20, 20, 40, 40],
                    Contents="Synthetic note",
                    P=page.obj,
                )
            )
            page.obj["/Annots"] = pikepdf.Array([note])
            pdf.save(path)
    profile = RecognitionProfile(
        name="mixed",
        revision=1,
        dpi=200,
        ocr=OCRRules(languages=("deu",), pages="all"),
    )
    observed = recognize_pdf(path, profile)
    classes = [o.text_source.page_class for o in observed.observations if o.kind == "text_source"]
    assert classes == ["scanned", "hybrid", "native", "scanned"]
    raw = json.loads(observed.model_dump_json())
    last_id = next(
        o["source_page_id"]
        for o in raw["observations"]
        if o["kind"] == "text_source" and o["source_page_id"].endswith(":4")
    )
    raw["observations"] = [
        o
        for o in raw["observations"]
        if o["source_page_id"] != last_id or o["kind"] == "text_source"
    ]
    stopped = next(o for o in raw["observations"] if o["source_page_id"] == last_id)
    stopped["raster"] = None  # as the parent records a page that the worker limits stopped
    stopped["text_source"].update(
        page_class=None, character_count=None, image_coverage=None, status="incomplete"
    )
    observation = tmp_path / "observations.json"
    observation.write_text(json.dumps(raw))
    run = tmp_path / "run"
    apply_batch_plan(
        create_batch_plan(
            [path],
            Layout(
                schema_version="layout/1",
                outputs=(LayoutOutput(pages=("1:1", "1:2", "1:3", "1:4")),),
            ),
        ),
        [path],
        run,
    )
    plan = create_textlayer_plan(run, [observation], profiles=(profile,))
    assert [p.reason for p in plan.outputs[0].pages] == ["ocr", "hybrid", "native", "incomplete"]
    target = tmp_path / "layer"
    apply_textlayer_plan(plan, run, [observation], target)
    result = independent(run / "result-1.pdf", target / "searchable-1.pdf")
    assert all(item["identical"] for item in result)
    # All skipped pages keep their stream digests; fresh verification catches a changed skip.
    for change in ("skip", "annotation", "resource", "crop", "font"):
        with pikepdf.open(target / "searchable-1.pdf") as pdf:
            if change == "skip":
                content = pdf.pages[1].obj.Contents
                (content if isinstance(content, pikepdf.Stream) else content[0]).write(b"0 0 m\n")
            elif change == "annotation":
                pdf.pages[0].obj.Annots[0].Contents = "Changed annotation"
            elif change == "resource":
                pdf.pages[0].obj.Resources.XObject[
                    next(iter(pdf.pages[0].Resources.XObject))
                ].write(b"wrong image")
            elif change == "crop":
                pdf.pages[0].cropbox = [0, 0, 300, 400]
            else:
                pdf.pages[0].obj.Resources.Font["/SPCAPText"].DescendantFonts[0].DW = 1
            data = io.BytesIO()
            pdf.save(data)
        with staged_batch_job(((run / "result-1.pdf").read_bytes(), data.getvalue()), 0) as (
            paths,
            _,
        ):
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
