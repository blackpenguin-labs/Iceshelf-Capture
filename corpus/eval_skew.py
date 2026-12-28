"""Measure the skew of synthetic pages turned by known angles, in both directions (#88)."""

import json
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from corpus.orientation_pages import CONTROLS, READABLE, pages
from corpus.scansim import Distortion, simulate
from iceshelf_capture.deskew_proposals import MIN_DESKEW_DEGREES, quantize_degrees
from iceshelf_capture.models_recognition import GeometryRules, RecognitionProfile
from iceshelf_capture.recognition import recognize_pdf

ANGLES = tuple(sign * angle for angle in (1, 2, 3, 4, 5, 7, 10) for sign in (1, -1))
# Everything the corpus has with text, the pages without a provable reading direction included.
KINDS = (*READABLE, *(kind for kind in CONTROLS if kind != "blank"))
# Three or more full lines: inside the documented range every page has to be measured.
FULL_LINES = ("short", "letter", "numbers")
SCANS = {
    "clean": {},
    "noisy": {"blur_radius": 0.8, "noise_amplitude": 20, "contrast": 0.7, "jpeg_quality": 60},
}
# Up to TOLERANCE an angle is right, up to IMPRECISE it still improves the page.
TOLERANCE, IMPRECISE = 0.3, 0.5
PROFILE = RecognitionProfile(
    name="skew-measurement",
    revision=1,
    dpi=200,
    geometry=GeometryRules(orientation=False, max_skew_degrees=12),
)


def judged(expected, item):
    """How good an angle is; ``hidden`` is a turned page that passes as level."""
    if item.skew_degrees is None:  # An angle beyond the maximum has a review and is judged.
        return "not_measured"
    if not expected:  # A level page must not be turned at all.
        return "right" if abs(quantize_degrees(item.skew_degrees)) < MIN_DESKEW_DEGREES else "wrong"
    error = abs(item.skew_degrees - expected)
    if error <= TOLERANCE:
        return "right"
    if abs(item.skew_degrees) < TOLERANCE:
        return "hidden"
    return "imprecise" if error <= IMPRECISE else "wrong"


def measured(path, scan, expected):
    result = recognize_pdf(path, PROFILE)
    rows = []
    for kind, item in zip(KINDS, result.observations, strict=True):
        found = item.skew_comparison
        rows.append(
            {
                "kind": kind,
                "scan": scan,
                "input_skew_ccw": expected,
                "skew_correction_cw": item.skew_degrees,
                "review": item.review,
                "layout": found.layout_degrees,
                "profile": found.profile_degrees,
                "distinctness": found.distinctness,
                "rival": found.rival,
                "result": judged(expected, item),
            }
        )
    return rows


def summarize(rows):
    def count(own):
        names = ("right", "imprecise", "wrong", "hidden", "not_measured")
        return {name: sum(row["result"] == name for row in own) for name in names}

    result = {
        "kinds": {
            f"{kind}/{scan}": count([r for r in rows if (r["kind"], r["scan"]) == (kind, scan)])
            for kind in KINDS
            for scan in SCANS
        },
        "total": count(rows),
        "not_right": [row for row in rows if row["result"] != "right"],
    }
    # A page that is not measured says so; a wrong or hidden angle would be believed.
    return result | {
        "ok": bool(rows)
        and not result["total"]["wrong"]
        and not result["total"]["hidden"]
        and all(row["result"] == "right" for row in rows if row["kind"] in FULL_LINES)
    }


def evaluate(angles=(0, *ANGLES)):
    native = pages(KINDS)
    with tempfile.TemporaryDirectory(prefix="iceshelf-capture-skew-") as directory:
        jobs = []
        # PDFium renders the scans in this process and is not thread-safe; recognition is.
        for scan, distortion in SCANS.items():
            for angle in angles:
                path = Path(directory) / f"{scan}-{angle}.pdf"
                path.write_bytes(simulate(native, [Distortion(skew_degrees=angle, **distortion)]))
                jobs.append((path, scan, angle))
        with ThreadPoolExecutor(max_workers=3) as pool:
            rows = [row for part in pool.map(lambda job: measured(*job), jobs) for row in part]
    return {"tool": "eval_skew", **summarize(rows)}


def main():
    result = evaluate()
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
