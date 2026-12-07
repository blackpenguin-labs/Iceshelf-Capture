"""Profile-bound confidence gate: real upside-down OCR, no-text and negative controls."""

import io
import json

import pikepdf
import pytest
from test_textlayer import independent, layer_profile
from test_textlayer import layer_run as source_layer_run

from corpus.scansim import Distortion, simulate
from corpus.testpack import build
from iceshelf_capture.batch_compose import create_batch_plan
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.models_batch import Layout, LayoutOutput
from iceshelf_capture.models_recognition import (
    OCRRules,
    RecognitionProfile,
    load_profile,
    profile_digest,
)
from iceshelf_capture.models_textlayer import TextLayerPlan
from iceshelf_capture.publication import sha256
from iceshelf_capture.recognition import recognize_pdf
from iceshelf_capture.status import run_status
from iceshelf_capture.textlayer_execution import apply_textlayer_plan
from iceshelf_capture.textlayer_planning import create_textlayer_plan, digest_plan

pytestmark = pytest.mark.tessdata

layer_run = source_layer_run


@pytest.fixture(scope="module")
def gated_run(tmp_path_factory):
    root = tmp_path_factory.mktemp("confidence-gate")
    pack, _ = build()
    with pikepdf.open(io.BytesIO(pack)) as pdf, pikepdf.Pdf.new() as sheet:
        sheet.pages.append(pdf.pages[4])
        data = io.BytesIO()
        sheet.save(data)
    scans = [
        simulate(data.getvalue(), [distortion])
        for distortion in (
            Distortion(),
            Distortion(upside_down=True, skew_degrees=-2.0),
        )
    ]
    source = root / "mixed.pdf"
    with pikepdf.Pdf.new() as pdf:
        for scan in scans:
            with pikepdf.open(io.BytesIO(scan)) as page:
                pdf.pages.append(page.pages[0])
        pdf.add_blank_page()
        pdf.save(source)
    profile = RecognitionProfile(
        name="confidence-gate", revision=1, dpi=300, ocr=OCRRules(languages=("deu",), pages="all")
    )
    observed = recognize_pdf(source, profile)
    observation = root / "observed.json"
    observation.write_text(observed.model_dump_json())
    run = root / "run"
    apply_batch_plan(
        create_batch_plan(
            [source],
            Layout(
                schema_version="layout/1",
                outputs=(LayoutOutput(pages=("1:1", "1:2", "1:3")),),
            ),
        ),
        [source],
        run,
    )
    return root, run, observation, profile, observed


def test_real_upside_down_and_zero_lines(gated_run):
    root, run, observation, profile, observed = gated_run
    plan = create_textlayer_plan(run, [observation], profiles=(profile,))
    pages = plan.outputs[0].pages
    assert [(p.decision, p.reason) for p in pages] == [
        ("add", "ocr"),
        ("skip", "low_confidence"),
        ("skip", "no_text"),
    ]
    for index in (0, 1):
        lines = [
            o
            for o in observed.observations
            if o.kind == "ocr_text" and o.source_page_id.endswith(f":{index + 1}")
        ]
        assert len(lines) == 8
        weighted = sum(o.confidence * len(o.value) for o in lines) / sum(
            len(o.value) for o in lines
        )
        assert pages[index].ocr_confidence == pytest.approx(weighted)
        assert pages[index].min_confidence == profile.ocr.min_confidence == 0.6
    assert pages[0].ocr_confidence > 0.8
    assert pages[1].ocr_confidence < 0.4
    assert pages[2].ocr_confidence is None and pages[2].min_confidence is None
    assert pages[1].stream_sha256 is None and pages[1].lines == ()
    target = root / "layer"
    manifest = apply_textlayer_plan(plan, run, [observation], target)
    assert manifest.outputs[0].output.pages == pages
    with (
        pikepdf.open(run / "result-1.pdf") as original,
        pikepdf.open(target / "searchable-1.pdf") as pdf,
    ):

        def contents(page):
            value = page.obj.get("/Contents", ())
            return [value] if isinstance(value, pikepdf.Stream) else list(value)

        assert len(contents(pdf.pages[0])) == len(contents(original.pages[0])) + 2
        for index in (1, 2):
            assert [s.read_bytes() for s in contents(pdf.pages[index])] == [
                s.read_bytes() for s in contents(original.pages[index])
            ]
    rows = independent(run / "result-1.pdf", target / "searchable-1.pdf")
    assert all(row["identical"] for row in rows)
    assert rows[0]["text"] and not rows[1]["text"] and not rows[2]["text"]
    assert run_status(target).state == "complete"


@pytest.mark.parametrize("change", ["threshold", "name", "revision", "missing"])
def test_profile_binding_mismatch(layer_run, change):
    _, _, run, observation, _, _, _ = layer_run
    raw = layer_profile().model_dump(mode="json")
    if change == "threshold":
        raw["ocr"]["min_confidence"] = 0.01
    elif change == "name":
        raw["name"] = "different"
    elif change == "revision":
        raw["revision"] = 2
    profiles = (
        () if change == "missing" else (RecognitionProfile.model_validate_json(json.dumps(raw)),)
    )
    with pytest.raises(CaptureError, match="profile hash/name/revision"):
        create_textlayer_plan(run, [observation], profiles=profiles)


@pytest.mark.parametrize(
    "confidence,long_conf,reason",
    [
        (0.1, 0.7, "ocr"),
        (0.9, 0.1, "low_confidence"),
        (0.6, 0.6, "ocr"),
    ],
)
def test_character_weighting_and_threshold_equality(
    layer_run, tmp_path, confidence, long_conf, reason
):
    _, _, run, observation, _, _, _ = layer_run
    raw = json.loads(observation.read_text())
    source = next(o for o in raw["observations"] if o["kind"] == "text_source")
    lines = [o for o in raw["observations"] if o["kind"] == "ocr_text"][:2]
    lines[0].update(value="a" * 100, confidence=long_conf)
    lines[1].update(value="b", confidence=confidence)
    raw["observations"] = [source, *lines]
    changed = tmp_path / "weighted.json"
    changed.write_text(json.dumps(raw))
    plan = create_textlayer_plan(run, [changed], profiles=(layer_profile(),))
    page = plan.outputs[0].pages[0]
    assert page.reason == reason
    assert page.ocr_confidence == pytest.approx((100 * long_conf + confidence) / 101)
    assert page.min_confidence == 0.6


def test_missing_confidence_rejected(layer_run, tmp_path):
    _, _, run, observation, _, _, _ = layer_run
    raw = json.loads(observation.read_text())
    next(o for o in raw["observations"] if o["kind"] == "ocr_text")["confidence"] = None
    changed = tmp_path / "unknown.json"
    changed.write_text(json.dumps(raw))
    with pytest.raises(CaptureError, match="nonempty text and confidence"):
        create_textlayer_plan(run, [changed], profiles=(layer_profile(),))


def test_embedded_profile_tamper_rejected_before_output(layer_run, tmp_path):
    _, _, run, observation, plan, _, _ = layer_run
    raw = plan.model_dump(mode="json")
    raw["observations"][0]["profile_content"]["ocr"]["min_confidence"] = 0.01
    modified = TextLayerPlan.model_validate_json(json.dumps(raw))
    raw["plan_digest"] = digest_plan(modified)
    modified = TextLayerPlan.model_validate_json(json.dumps(raw))
    target = tmp_path / "forged"
    with pytest.raises(CaptureError, match="profile hash/name/revision"):
        apply_textlayer_plan(modified, run, [observation], target)
    assert not target.exists()


def test_cli_requires_bound_profile(layer_run, tmp_path):
    from typer.testing import CliRunner

    from iceshelf_capture.cli import app

    _, _, run, observation, _, _, _ = layer_run
    profile_path = tmp_path / "profile.json"
    profile_path.write_text(layer_profile().model_dump_json(indent=2))
    assert profile_digest(load_profile(profile_path)) == layer_profile_digest(layer_run)
    assert sha256(profile_path.read_bytes()) != layer_profile_digest(layer_run)
    output = tmp_path / "plan.json"
    args = [
        "textlayer",
        "plan",
        str(run),
        "--observations",
        str(observation),
        "--output",
        str(output),
    ]
    assert CliRunner().invoke(app, args).exit_code == 2
    assert not output.exists()
    result = CliRunner().invoke(app, [*args, "--profile", str(profile_path)])
    assert result.exit_code == 0, result.output
    assert json.loads(output.read_text())["schema_version"] == "textlayer-plan/3"


def layer_profile_digest(context):
    return context[4].observations[0].profile_sha256
