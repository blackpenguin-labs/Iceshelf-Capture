"""Calibrate OSD confidence and clockwise skew on synthetic OCR sheets only."""

import io
import json
import sys
import tempfile
from pathlib import Path

import pikepdf

from corpus.eval_ocr import PROFILE, metrics
from corpus.scansim import Distortion, simulate
from corpus.testpack import build
from iceshelf_capture.models_recognition import load_profile
from iceshelf_capture.recognition import recognize_pdf


def sheet():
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
    return stream.getvalue(), truth


def rotated(data, rotation):
    with pikepdf.open(io.BytesIO(data)) as pdf:
        pdf.pages[0].obj.Rotate = rotation
        stream = io.BytesIO()
        pdf.save(stream)
    return stream.getvalue()


def sparse_sheet(native, height):
    """Keep only the first few synthetic lines for OSD's insufficient-evidence controls."""
    with pikepdf.open(io.BytesIO(native)) as pdf:
        _, _, width, top = map(float, pdf.pages[0].obj.MediaBox)
        pdf.pages[0].obj.CropBox = [0, top - height, width, top]
        stream = io.BytesIO()
        pdf.save(stream)
    return stream.getvalue()


def evaluate():
    native, truth = sheet()
    profile = load_profile(PROFILE)
    rows = []
    with tempfile.TemporaryDirectory(prefix="iceshelf-capture-orientation-") as directory:
        root = Path(directory)
        for skew in (0, 2, -2):
            scan = simulate(native, [Distortion(skew_degrees=skew)])
            for rotation in (0, 90, 180, 270):
                path = root / f"scan-{skew}-{rotation}.pdf"
                path.write_bytes(rotated(scan, rotation))
                result = recognize_pdf(path, profile)
                orientation = next(o for o in result.observations if o.kind == "orientation")
                measured = next(o for o in result.observations if o.kind == "skew")
                rows.append(
                    {
                        "rotate": rotation,
                        "input_skew_ccw": skew,
                        "correction_cw": orientation.orientation_degrees,
                        "osd_confidence": orientation.orientation_confidence,
                        "review": orientation.review,
                        "skew_correction_cw": measured.skew_degrees,
                        "ok": orientation.orientation_degrees == (-rotation) % 360
                        and not orientation.review
                        and not measured.review
                        and abs(measured.skew_degrees - skew) < 0.3,
                    }
                )
        sparse = []
        for height in (95, 140, 185, 230):
            path = root / f"sparse-{height}.pdf"
            path.write_bytes(simulate(sparse_sheet(native, height), [Distortion()]))
            result = recognize_pdf(path, profile)
            item = next(o for o in result.observations if o.kind == "orientation")
            sparse.append(
                {
                    "height_pt": height,
                    "osd_confidence": item.orientation_confidence,
                    "correction_cw": item.orientation_degrees,
                    "review": item.review,
                    "ok": bool(item.review),
                }
            )
        upside = root / "upside.pdf"
        upside.write_bytes(simulate(native, [Distortion(upside_down=True, skew_degrees=-2)]))
        baseline = profile.model_dump()
        baseline["geometry"] = None
        from iceshelf_capture.models_recognition import RecognitionProfile

        scores = {}
        for name, policy in (
            ("before", RecognitionProfile.model_validate(baseline)),
            ("after", profile),
        ):
            result = recognize_pdf(upside, policy)
            scores[name] = metrics(
                truth, "\n".join(o.value for o in result.observations if o.kind == "ocr_text")
            )
    return {
        "tool": "eval_orientation",
        "orientations": rows,
        "sparse_controls": sparse,
        "upside_down": scores,
        "threshold": profile.geometry.min_orientation_confidence,
        "ok": all(row["ok"] for row in rows + sparse)
        and scores["after"]["cer"] <= 0.02
        and scores["after"]["word_recall"] >= 0.95,
    }


def main():
    result = evaluate()
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
