"""Calibrate OSD, the OCR comparison, and clockwise skew on synthetic pages only."""

import io
import json
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pikepdf

from corpus.eval_ocr import PROFILE, metrics
from corpus.orientation_pages import CONTROLS, READABLE, pages
from corpus.scansim import Distortion, simulate
from corpus.testpack import build
from iceshelf_capture.models_recognition import (
    GeometryRules,
    OCRRules,
    OrientationComparisonRules,
    RecognitionProfile,
    load_profile,
)
from iceshelf_capture.orientation_comparison import correction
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


CERTAIN = GeometryRules().min_orientation_confidence
# No OSD result counts as certain here, so that every page kind goes through the comparison.
COMPARISON = RecognitionProfile(
    name="orientation-comparison",
    revision=1,
    dpi=200,
    ocr=OCRRules(languages=("deu",), pages="scanned"),
    geometry=GeometryRules(
        min_orientation_confidence=1000, ocr_comparison=OrientationComparisonRules()
    ),
)
SEEDS = 3


KINDS = [kind for kind in (*READABLE, *CONTROLS) for _ in range(4)]


def compared_scan(seed, root):
    """Every page kind in all four directions."""
    tilt = Distortion(skew_degrees=(0, 1.5, -1.5)[seed % 3], noise_amplitude=4)
    with pikepdf.open(io.BytesIO(simulate(pages(KINDS, seed=seed), [tilt], seed=seed))) as pdf:
        for index, page in enumerate(pdf.pages):
            page.obj.Rotate = 90 * (index % 4)
        path = root / f"compared-{seed}.pdf"
        pdf.save(path)
    return path


def judged(kind, expected, osd, turn):
    """The wrong turns of the certain OSD result and of the comparison, each on its own.

    The comparison profile never applies the OSD result, so an OSD error is no error of the
    comparison. No direction can be proved on a control page: the comparison leaves it alone.
    """
    allowed = (None,) if kind in CONTROLS else (None, expected)
    return {"wrong_osd": osd not in (None, expected), "wrong": turn not in allowed}


def compared(seed, path):
    """One row per page of a compared scan."""
    result = recognize_pdf(path, COMPARISON)
    found = [o for o in result.observations if o.kind == "orientation"]
    rows = []
    for index, (kind, item) in enumerate(zip(KINDS, found, strict=True)):
        turn = correction(item, COMPARISON.geometry)
        certain = item.orientation_confidence is not None and item.orientation_confidence >= CERTAIN
        osd = item.orientation_degrees if certain else None
        expected = -90 * (index % 4) % 360
        rows.append(
            {
                "kind": kind,
                "seed": seed,
                "rotate": 90 * (index % 4),
                "osd_confidence": item.orientation_confidence,
                "certain_osd_cw": osd,
                "compared": item.orientation_comparison is not None,
                "comparison_cw": turn,
                **judged(kind, expected, osd, turn),
            }
        )
    return rows


def summarize(rows):
    """The gate needs both: no wrong turn, and a comparison on every page made for it.

    A page over the worker limits loses its comparison and is never turned, so ``wrong_turns``
    alone would pass a run in which nothing was compared.
    """
    result = {
        "kinds": {
            kind: {
                "pages": len(own),
                "certain_osd": sum(row["certain_osd_cw"] is not None for row in own),
                "decided_by_comparison": sum(row["comparison_cw"] is not None for row in own),
            }
            for kind in (*READABLE, *CONTROLS)
            for own in [[row for row in rows if row["kind"] == kind]]
        },
        "wrong_turns": [row for row in rows if row["wrong"]],
        "not_compared": [row for row in rows if not row["compared"]],
        # Reported only: OSD has its own acceptance pages below.
        "wrong_osd_results": [row for row in rows if row["wrong_osd"]],
    }
    return result | {"ok": bool(rows) and not result["wrong_turns"] and not result["not_compared"]}


def evaluate_comparison(seeds=SEEDS):
    with tempfile.TemporaryDirectory(prefix="iceshelf-capture-comparison-") as directory:
        # PDFium renders the scans in this process and is not thread-safe; recognition is.
        scans = [compared_scan(seed, Path(directory)) for seed in range(seeds)]
        with ThreadPoolExecutor(max_workers=3) as pool:
            rows = [row for part in pool.map(compared, range(seeds), scans) for row in part]
    return summarize(rows)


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
        scores = {}
        for name, policy in (
            ("before", RecognitionProfile.model_validate(baseline)),
            ("after", profile),
        ):
            result = recognize_pdf(upside, policy)
            scores[name] = metrics(
                truth, "\n".join(o.value for o in result.observations if o.kind == "ocr_text")
            )
    comparison = evaluate_comparison()
    return {
        "tool": "eval_orientation",
        "comparison": comparison,
        "orientations": rows,
        "sparse_controls": sparse,
        "upside_down": scores,
        "threshold": profile.geometry.min_orientation_confidence,
        "ok": all(row["ok"] for row in rows + sparse)
        and scores["after"]["cer"] <= 0.02
        and scores["after"]["word_recall"] >= 0.95
        and comparison["ok"],
    }


def main():
    result = evaluate()
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
