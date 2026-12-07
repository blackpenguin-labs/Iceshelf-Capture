"""Content quarter-turns (not /Rotate) through the full text-layer CLI pipeline."""

import json
import subprocess
import sys

import pikepdf

from corpus.eval_ocr import MAX_CER, MIN_WORD_RECALL, PROFILE, metrics


def content_turn(source, target, degrees):
    with pikepdf.open(source) as pdf:
        page = pdf.pages[0]
        width, height = map(float, page.obj.MediaBox[2:])
        matrix = f"0 -1 1 0 0 {width}" if degrees == 90 else f"0 1 -1 0 {height} 0"
        page.obj.Contents = pdf.make_stream(
            b"q " + matrix.encode() + b" cm\n" + page.obj.Contents.read_bytes() + b"\nQ\n"
        )
        page.obj.MediaBox = [0, 0, height, width]
        page.obj.CropBox = [0, 0, height, width]
        page.obj.Rotate = 0
        pdf.save(target)


def evaluate_quarter_turns(root, source, truth, cli, reader):
    rows = []
    for degrees in (90, 270):
        work = root / f"content-{degrees}"
        work.mkdir()
        turned, observed = work / "input.pdf", work / "observed.json"
        content_turn(source, turned, degrees)
        cli("recognize", turned, "--profile", PROFILE, "--output", observed)
        obs = json.loads(observed.read_text())["observations"]
        applied = next(
            o["text_source"]["orientation_applied"] for o in obs if o["kind"] == "text_source"
        )
        layout = work / "layout.json"
        layout.write_text(
            json.dumps(
                {"schema_version": "layout/1", "outputs": [{"pages": ["1:1"]}], "exclusions": []}
            )
        )
        compose, run = work / "compose.json", work / "run"
        cli("plan", "compose", "--input", turned, "--layout", layout, "--output", compose)
        cli("apply", compose, "--input", turned, "--output-dir", run)
        plan, target = work / "layer.json", work / "layer"
        cli(
            "textlayer",
            "plan",
            run,
            "--observations",
            observed,
            "--profile",
            PROFILE,
            "--output",
            plan,
        )
        cli(
            "textlayer",
            "apply",
            plan,
            "--run",
            run,
            "--observations",
            observed,
            "--output-dir",
            target,
        )
        read = json.loads(
            subprocess.check_output(
                [
                    sys.executable,
                    "-I",
                    "-c",
                    reader,
                    str(run / "result-1.pdf"),
                    str(target / "searchable-1.pdf"),
                    str(plan),
                ],
                text=True,
            )
        )[0]
        page = json.loads(plan.read_text())["outputs"][0]["pages"][0]
        # PDFium's full-page spatial order reverses columns on clockwise content.
        # Extract each source quad independently, in the observed reading direction.
        scores = metrics(truth, read["reading_order_text"])
        rows.append(
            {
                "content_turn": degrees,
                "orientation_applied": applied,
                "decision": page["decision"],
                "placement_error_pt": read["placement_error_pt"],
                "pixel_identical": read["pixel_identical"],
                **scores,
                "ok": applied == (-degrees) % 360
                and page["decision"] == "add"
                and read["pixel_identical"]
                and scores["cer"] <= MAX_CER
                and scores["word_recall"] >= MIN_WORD_RECALL,
            }
        )
    return rows
