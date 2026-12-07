"""Text layer on deskewed pages: quads mapped through the matrix, placement verified (#12)."""

import io
import json
import math
import subprocess
import sys

import pikepdf
import pytest
from test_deskew_apply import shifted_origin

from corpus.scansim import Distortion, simulate
from corpus.testpack import build
from iceshelf_capture.batch_compose import create_batch_plan
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.models_batch import DeskewRecord, LayoutOutputV2, LayoutV2
from iceshelf_capture.models_recognition import OCRRules, RecognitionProfile
from iceshelf_capture.publication import canonical_json, sha256
from iceshelf_capture.recognition import recognize_pdf
from iceshelf_capture.status import run_status
from iceshelf_capture.textlayer_execution import apply_textlayer_plan
from iceshelf_capture.textlayer_planning import create_textlayer_plan, digest_plan

pytestmark = pytest.mark.tessdata

SKEW = 2.5


@pytest.fixture(scope="module")
def deskewed_layer_run(tmp_path_factory):
    root = tmp_path_factory.mktemp("deskew-textlayer")
    pack, _ = build()
    with pikepdf.open(io.BytesIO(pack)) as pdf:
        for index in reversed(range(len(pdf.pages))):
            if index != 4:
                del pdf.pages[index]
        buffer = io.BytesIO()
        pdf.save(buffer)
    source = root / "scan.pdf"
    source.write_bytes(simulate(buffer.getvalue(), [Distortion(skew_degrees=SKEW)]))
    profile = RecognitionProfile(
        name="deskew-layer", revision=1, dpi=200, ocr=OCRRules(languages=("deu",))
    )
    observed = recognize_pdf(source, profile)
    observation = root / "observations.json"
    observation.write_text(observed.model_dump_json())
    plan = create_batch_plan(
        [source],
        LayoutV2(
            schema_version="layout/2",
            # A mixed output: the second occurrence of the same source has no deskew.
            outputs=(LayoutOutputV2(pages=(f"1:1~{SKEW:.2f}", "1:1+copy")),),
        ),
    )
    assert plan.schema_version == "plan/4"
    run = root / "run"
    apply_batch_plan(plan, [source], run)
    layer = create_textlayer_plan(run, [observation], profiles=(profile,))
    target = root / "searchable"
    manifest = apply_textlayer_plan(layer, run, [observation], target)
    return root, source, run, observation, layer, target, manifest


READER = """
import json, sys
from typing import Annotated
import pypdfium2 as p
from pydantic import Field, TypeAdapter
from iceshelf_capture.models_textlayer import TextLayerPlan, TextLayerPlanV4
from iceshelf_capture.native_textlayer_state import placement_error
adapter = TypeAdapter(
    Annotated[TextLayerPlan | TextLayerPlanV4, Field(discriminator="schema_version")]
)
plan = adapter.validate_json(open(sys.argv[3]).read())
with p.PdfDocument(sys.argv[1]) as a, p.PdfDocument(sys.argv[2]) as b:
    rows = []
    for i in range(len(a)):
        x, y = a[i], b[i]
        t = y.get_textpage()
        xb = x.render(scale=150/72).to_pil()
        yb = y.render(scale=150/72).to_pil()
        rows.append({
            "pixel_identical": xb.size == yb.size and xb.tobytes() == yb.tobytes(),
            "text": t.get_text_bounded(),
            "placement_error_pt": placement_error(t, plan.outputs[0].pages[i]),
        })
        t.close(); x.close(); y.close()
    print(json.dumps(rows))
"""


def independent(run, target, plan):
    # A separate process: independent of the native writer and verifier.
    return json.loads(
        subprocess.check_output(
            [sys.executable, "-I", "-c", READER, str(run), str(target), str(plan)],
            text=True,
        )
    )


def test_deskewed_page_gets_a_correctly_placed_layer(deskewed_layer_run, tmp_path):
    _, _, run, observation, layer, target, manifest = deskewed_layer_run
    # A deskew-aware run plans and publishes as the additive /4 pair; the completed
    # run directory stays fully inspectable (status validates plan, manifest, receipt).
    assert layer.schema_version == "textlayer-plan/4"
    assert manifest.schema_version == "textlayer-manifest/4"
    assert run_status(target).state == "complete"
    page = layer.outputs[0].pages[0]
    assert page.decision == "add" and page.reason == "ocr"
    assert page.deskew is not None and page.deskew.degrees == SKEW
    # The plain copy keeps unmapped quads and no deskew record.
    plain = layer.outputs[0].pages[1]
    assert plain.decision == "add" and plain.deskew is None
    plan_file = tmp_path / "layer.json"
    plan_file.write_text(layer.model_dump_json())
    rows = independent(run / "result-1.pdf", target / "searchable-1.pdf", plan_file)
    # The deskew matrix moved the ink; the mapped quads sit on it within the placement bound.
    assert 0 < rows[0]["placement_error_pt"] <= 2.0
    text = " ".join(rows[0]["text"].split())
    assert page.lines and all(" ".join(line.text.split()) in text for line in page.lines)
    # The invisible layer changes no rendered pixel of either derivative page.
    assert all(row["pixel_identical"] for row in rows)
    assert manifest.outputs[0].output.pages[0].deskew == page.deskew
    assert manifest.outputs[0].output.pages[1].deskew is None


def test_mapped_quads_rotate_the_observations(deskewed_layer_run):
    _, _, _, observation, layer, _, _ = deskewed_layer_run
    raw = json.loads(observation.read_text())
    ocr = next(o for o in raw["observations"] if o["kind"] == "ocr_text")
    line = layer.outputs[0].pages[0].lines[0]
    original = tuple(tuple(point) for point in ocr["location"])
    assert line.polygon != original  # the quads were mapped, not copied

    def lengths(polygon):
        edges = zip(polygon, polygon[1:] + polygon[:1], strict=True)
        return [round(math.dist(a, b), 6) for a, b in edges]

    # A rotation about the CropBox center preserves every edge length; the matrix is
    # quantized to the written six decimals, so the invariance holds to that precision.
    assert lengths(line.polygon) == pytest.approx(lengths(original), abs=1e-3)


@pytest.fixture(scope="module")
def large_origin_layer_run(tmp_path_factory):
    # The same deskewed OCR flow with the page moved into a large-origin user space
    # (CropBox origin near 1e5): rendered and text-layer placement must still verify
    # with the quantized-once matrix (fix: the written matrix is the recorded one).
    root = tmp_path_factory.mktemp("deskew-textlayer-origin")
    pack, _ = build()
    with pikepdf.open(io.BytesIO(pack)) as pdf:
        for index in reversed(range(len(pdf.pages))):
            if index != 4:
                del pdf.pages[index]
        buffer = io.BytesIO()
        pdf.save(buffer)
    source = root / "scan.pdf"
    source.write_bytes(
        shifted_origin(
            simulate(buffer.getvalue(), [Distortion(skew_degrees=SKEW)]), origin=100000.0
        )
    )
    profile = RecognitionProfile(
        name="deskew-layer", revision=1, dpi=200, ocr=OCRRules(languages=("deu",))
    )
    observed = recognize_pdf(source, profile)
    observation = root / "observations.json"
    observation.write_text(observed.model_dump_json())
    plan = create_batch_plan(
        [source],
        LayoutV2(
            schema_version="layout/2",
            outputs=(LayoutOutputV2(pages=(f"1:1~{SKEW:.2f}",)),),
        ),
    )
    run = root / "run"
    apply_batch_plan(plan, [source], run)
    layer = create_textlayer_plan(run, [observation], profiles=(profile,))
    target = root / "searchable"
    manifest = apply_textlayer_plan(layer, run, [observation], target)
    return root, source, run, observation, layer, target, manifest


def test_large_origin_deskew_places_the_text_layer(large_origin_layer_run, tmp_path):
    _, _, run, observation, layer, target, manifest = large_origin_layer_run
    page = layer.outputs[0].pages[0]
    assert page.decision == "add" and page.deskew is not None
    assert min(page.deskew.matrix) < -4000.0  # the origin magnitude reached the wrapper
    plan_file = tmp_path / "layer.json"
    plan_file.write_text(layer.model_dump_json())
    rows = independent(run / "result-1.pdf", target / "searchable-1.pdf", plan_file)
    # The placement check ran inside the fresh worker; the reader confirms the value.
    assert 0 < rows[0]["placement_error_pt"] <= 2.0
    assert rows[0]["pixel_identical"]


def layer_profile():
    return RecognitionProfile(
        name="deskew-layer", revision=1, dpi=200, ocr=OCRRules(languages=("deu",))
    )


def forged_run(run, tmp_path, mutate):
    """A consistent copy of the run directory with one deskew record field mutated.

    The manifest hash in COMPLETE is recomputed so the run stays status-complete; the
    mutation is isolated to the deskew provenance validation.
    """
    target = tmp_path / "forged-run"
    target.mkdir()
    manifest = json.loads((run / "manifest.json").read_bytes())
    mutate(manifest["outputs"][0]["pages"][0]["deskew"])
    (target / "manifest.json").write_bytes(canonical_json(manifest) + b"\n")
    (target / "plan.json").write_bytes((run / "plan.json").read_bytes())
    (target / "result-1.pdf").write_bytes((run / "result-1.pdf").read_bytes())
    receipt = json.loads((run / "COMPLETE").read_bytes())
    receipt["manifest_sha256"] = sha256((target / "manifest.json").read_bytes())
    (target / "COMPLETE").write_bytes(canonical_json(receipt) + b"\n")
    return target


def test_mutated_angle_is_rejected(deskewed_layer_run, tmp_path):
    # The angle no longer matches the composition plan's deskew_degrees, so completed-run
    # verification rejects it before text-layer planning compares occurrences.
    _, _, run, observation, _, _, _ = deskewed_layer_run
    target = forged_run(run, tmp_path, lambda record: record.update(degrees=-SKEW))
    with pytest.raises(
        CaptureError, match=r"Text layer requires a verified completed plan/3 run\."
    ):
        create_textlayer_plan(target, [observation], profiles=(layer_profile(),))


def test_mutated_matrix_is_rejected(deskewed_layer_run, tmp_path):
    # The angle and the P/S hashes stay consistent; only the recorded matrix is wrong,
    # so only the fresh provenance worker (matrix vs the run page's CropBox and the
    # exact wrapper) can catch it.
    _, _, run, observation, _, _, _ = deskewed_layer_run

    def shifted_translation(record):
        matrix = list(record["matrix"])
        matrix[4] += 5.0  # the page would render 5 pt off; angle and hashes stay valid
        record["matrix"] = matrix

    target = forged_run(run, tmp_path, shifted_translation)
    with pytest.raises(CaptureError, match="OUTPUT_INVALID"):
        create_textlayer_plan(target, [observation], profiles=(layer_profile(),))


def test_mutated_wrapper_hash_is_rejected(deskewed_layer_run, tmp_path):
    # A wrong P hash fails against the run page's actual first content stream.
    _, _, run, observation, _, _, _ = deskewed_layer_run
    target = forged_run(run, tmp_path, lambda record: record.update(prefix_sha256="0" * 64))
    with pytest.raises(CaptureError, match="OUTPUT_INVALID"):
        create_textlayer_plan(target, [observation], profiles=(layer_profile(),))


def test_wrong_matrix_plan_is_rejected(deskewed_layer_run, tmp_path):
    _, _, run, observation, layer, _, _ = deskewed_layer_run
    record = layer.outputs[0].pages[0].deskew
    assert record is not None
    forged_page = (
        layer.outputs[0]
        .pages[0]
        .model_copy(
            update={
                "deskew": DeskewRecord(  # a wrong sign would double the tilt
                    degrees=-record.degrees,
                    matrix=record.matrix,
                    prefix_sha256=record.prefix_sha256,
                    suffix_sha256=record.suffix_sha256,
                )
            }
        )
    )
    forged_output = layer.outputs[0].model_copy(
        update={"pages": (forged_page, *layer.outputs[0].pages[1:])}
    )
    forged = layer.model_copy(update={"outputs": (forged_output,)})
    forged = forged.model_copy(update={"plan_digest": digest_plan(forged)})
    with pytest.raises(CaptureError, match="stale or contradicts"):
        apply_textlayer_plan(forged, run, [observation], tmp_path / "forged")
    assert not (tmp_path / "forged").exists()
