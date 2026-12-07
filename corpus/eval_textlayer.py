"""CLI end-to-end searchable OCR sheet; independent extraction and 150-DPI pixels."""

import io
import json
import subprocess
import sys
import tempfile
from pathlib import Path

import pikepdf

from corpus.eval_ocr import MAX_CER, MIN_WORD_RECALL, PROFILE, metrics, normalize
from corpus.scansim import Distortion, simulate
from corpus.testpack import build

READER = """
import json, sys
import pypdfium2 as p
from iceshelf_capture.models_textlayer import TextLayerPlan
from iceshelf_capture.native_textlayer_state import placement_error
plan = TextLayerPlan.model_validate_json(open(sys.argv[3]).read())
with p.PdfDocument(sys.argv[1]) as a, p.PdfDocument(sys.argv[2]) as b:
    rows=[]
    for i in range(len(a)):
        x,y=a[i],b[i]
        t=y.get_textpage()
        xb=x.render(scale=150/72).to_pil()
        yb=y.render(scale=150/72).to_pil()
        planned = plan.outputs[0].pages[i]
        mx0, _, _, my1 = planned.media_box
        ordered = []
        for line in planned.lines:
            points = [(mx0+u, my1-v) for u,v in line.polygon]
            ordered.append(t.get_text_bounded(
                left=min(p[0] for p in points), bottom=min(p[1] for p in points),
                right=max(p[0] for p in points), top=max(p[1] for p in points)))
        rows.append({'reading_order_text': '\\n'.join(ordered),
                     'pixel_identical': xb.size==yb.size and xb.tobytes()==yb.tobytes(),
                     'text': t.get_text_bounded(),
                     'placement_error_pt': placement_error(t, plan.outputs[0].pages[i])})
        t.close();x.close();y.close()
    print(json.dumps(rows))
"""


def cli(*args):
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            "from iceshelf_capture.cli import app; app()",
            *map(str, args),
        ],
        text=True,
        capture_output=True,
        check=True,
    )
    return json.loads(result.stdout)


def evaluate():
    pack, labels = build()
    with pikepdf.open(io.BytesIO(pack)) as pdf:
        for index in reversed(range(len(pdf.pages))):
            if index != 4:
                del pdf.pages[index]
        stream = io.BytesIO()
        pdf.save(stream)
    truth = "\n".join(
        line.text for line in sorted(labels.sheets[4].lines, key=lambda line: line.origin[1])
    )
    with tempfile.TemporaryDirectory(prefix="iceshelf-capture-textlayer-eval-") as directory:
        root = Path(directory)
        source = root / "scan.pdf"
        source.write_bytes(simulate(stream.getvalue(), [Distortion()]))
        unbalanced_cm = root / "unbalanced-cm.pdf"
        with pikepdf.open(source) as pdf:
            content = pdf.pages[0].obj.Contents
            content.write(content.read_bytes().removeprefix(b"q ").removesuffix(b" Q"))
            pdf.save(unbalanced_cm)
        cm_observed = root / "cm-observations.json"
        cli("recognize", unbalanced_cm, "--profile", PROFILE, "--output", cm_observed)
        upside_down = root / "upside-down.pdf"
        upside_down.write_bytes(
            simulate(
                stream.getvalue(),
                [
                    Distortion(upside_down=True, skew_degrees=-2.0),
                ],
            )
        )
        observed, layout = root / "observations.json", root / "layout.json"
        upside_observed = root / "upside-observations.json"
        cli("recognize", source, "--profile", PROFILE, "--output", observed)
        cli("recognize", upside_down, "--profile", PROFILE, "--output", upside_observed)
        layout.write_text(
            json.dumps(
                {
                    "schema_version": "layout/1",
                    "outputs": [
                        {
                            "pages": [
                                "1:1",
                                "1:1@90+copy",
                                "1:1@180+copy",
                                "1:1@270+copy",
                                "3:1",
                                "2:1",
                            ]
                        }
                    ],
                    "exclusions": [],
                }
            )
        )
        compose, run = root / "compose.json", root / "run"
        cli(
            "plan",
            "compose",
            "--input",
            source,
            "--input",
            upside_down,
            "--input",
            unbalanced_cm,
            "--layout",
            layout,
            "--output",
            compose,
        )
        cli(
            "apply",
            compose,
            "--input",
            source,
            "--input",
            upside_down,
            "--input",
            unbalanced_cm,
            "--output-dir",
            run,
        )
        plan, target = root / "layer.json", root / "layer"
        planned = cli(
            "textlayer",
            "plan",
            run,
            "--observations",
            observed,
            "--observations",
            upside_observed,
            "--observations",
            cm_observed,
            "--profile",
            PROFILE,
            "--output",
            plan,
        )
        applied = cli(
            "textlayer",
            "apply",
            plan,
            "--run",
            run,
            "--observations",
            observed,
            "--observations",
            upside_observed,
            "--observations",
            cm_observed,
            "--output-dir",
            target,
        )
        read = json.loads(
            subprocess.check_output(
                [
                    sys.executable,
                    "-I",
                    "-c",
                    READER,
                    str(run / "result-1.pdf"),
                    str(target / "searchable-1.pdf"),
                    str(plan),
                ],
                text=True,
            )
        )
        observations = json.loads(observed.read_text())
        lines = [o["value"] for o in observations["observations"] if o["kind"] == "ocr_text"]
        scores = metrics(truth, read[0]["text"])
        all_lines = all(
            normalize(line) in normalize(row["text"]) for row in read[:5] for line in lines
        )
        pages = json.loads(plan.read_text())["outputs"][0]["pages"]
        scenarios = {}
        for name, page in (
            ("clean", pages[0]),
            ("unbalanced-cm", pages[4]),
            ("upside-down", pages[-1]),
        ):
            scenarios[name] = {
                key: page[key]
                for key in (
                    "decision",
                    "reason",
                    "ocr_confidence",
                    "min_confidence",
                    "line_count",
                )
            }
        upside_lines = [
            o["value"]
            for o in json.loads(upside_observed.read_text())["observations"]
            if o["kind"] == "ocr_text"
        ]
        scenarios["upside-down"]["observed_ocr_quality"] = metrics(truth, "\n".join(upside_lines))
        result = {
            "tool": "eval_textlayer",
            **scores,
            "extracted_lines_per_page": len(lines),
            "pages": len(read),
            "rotations": [0, 90, 180, 270, 0, 0],
            "max_placement_error_pt": max(row["placement_error_pt"] for row in read),
            "scenarios": scenarios,
            "upside_down_has_text_layer": bool(normalize(read[-1]["text"])),
            "upside_down_extracted_quality": metrics(truth, read[-1]["text"]),
            "pixel_identical_150_dpi": all(r["pixel_identical"] for r in read),
            "every_planned_line_extracted": all_lines,
            "plan_summary": planned["pages"],
            "apply_summary": applied["pages"],
        }
        from corpus.eval_quarter_textlayer import evaluate_quarter_turns

        result["content_quarter_turns"] = evaluate_quarter_turns(root, source, truth, cli, READER)
        result["ok"] = (
            all(row["ok"] for row in result["content_quarter_turns"])
            and result["pixel_identical_150_dpi"]
            and all_lines
            and all(page["decision"] == "add" for page in pages[:5])
            and scenarios["upside-down"]["decision"] == "add"
            and result["upside_down_has_text_layer"]
            and all(normalize(line) in normalize(read[-1]["text"]) for line in upside_lines)
            and result["upside_down_extracted_quality"]["cer"] <= MAX_CER
            and result["upside_down_extracted_quality"]["word_recall"] >= MIN_WORD_RECALL
            and scores["cer"] <= MAX_CER
            and scores["word_recall"] >= MIN_WORD_RECALL
        )
        return result


def main():
    result = evaluate()
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
