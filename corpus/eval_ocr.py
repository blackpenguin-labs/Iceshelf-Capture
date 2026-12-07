"""Measure OCR CER/word recall and page classes against synthetic labeled text (#11a)."""

import io
import json
import re
import sys
import tempfile
from collections import Counter
from pathlib import Path

import pikepdf

from corpus.scansim import Distortion, simulate
from corpus.testpack import build
from iceshelf_capture.models_recognition import load_profile
from iceshelf_capture.publication import sha256
from iceshelf_capture.recognition import recognize_pdf

PROFILE = Path(__file__).parent / "profiles" / "testpack-orientation.json"
SCENARIOS = (
    ("clean", Distortion()),
    ("shift", Distortion(shift=(8.0, 10.0))),
    ("skew3", Distortion(skew_degrees=3.0)),
    ("upside-down", Distortion(upside_down=True, skew_degrees=-2.0)),
    ("mild", Distortion(skew_degrees=1, blur_radius=0.3, noise_amplitude=5, jpeg_quality=80)),
    (
        "harsh",
        Distortion(
            skew_degrees=4, blur_radius=1, noise_amplitude=20, contrast=0.65, jpeg_quality=50
        ),
    ),
)
# Regression gates calibrated from the clean/mild measurements documented in corpus/README.md.
MAX_CER = 0.02
MIN_WORD_RECALL = 0.95


def normalize(text):
    return " ".join(text.split())


def distance(left, right):
    previous = list(range(len(right) + 1))
    for row, a in enumerate(left, 1):
        current = [row]
        for column, b in enumerate(right, 1):
            current.append(
                min(current[-1] + 1, previous[column] + 1, previous[column - 1] + (a != b))
            )
        previous = current
    return previous[-1]


def metrics(reference, actual):
    reference, actual = normalize(reference), normalize(actual)

    def words(text):
        return Counter(re.findall(r"\w+", text.lower()))

    expected, found = words(reference), words(actual)
    return {
        "cer": round(distance(reference, actual) / max(1, len(reference)), 4),
        "word_recall": round(sum((expected & found).values()) / max(1, expected.total()), 4),
    }


def evaluate():
    data, labels = build()
    with pikepdf.open(io.BytesIO(data)) as pdf:
        for index in reversed(range(len(pdf.pages))):
            if index != 4:
                del pdf.pages[index]
        output = io.BytesIO()
        pdf.save(output)
    native = output.getvalue()
    # Reading order, not label insertion order (the footer is drawn first).
    truth = "\n".join(
        line.text for line in sorted(labels.sheets[4].lines, key=lambda line: line.origin[1])
    )
    profile = load_profile(PROFILE)
    measured, classes = [], {}
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "source.pdf"
        for name, content in [
            ("native", native),
            *((name, simulate(native, [distortion])) for name, distortion in SCENARIOS),
        ]:
            path.unlink(missing_ok=True)
            with path.open("xb") as stream:
                stream.write(content)
            before = sha256(content)
            result = recognize_pdf(path, profile)
            assert sha256(path.read_bytes()) == before == result.source_sha256
            source = next(o for o in result.observations if o.kind == "text_source")
            classes[name] = {
                "class": source.text_source.page_class,
                "characters": source.text_source.character_count,
                "image_coverage": source.text_source.image_coverage,
            }
            if name == "native":
                continue
            text = "\n".join(o.value for o in result.observations if o.kind == "ocr_text")
            scores = metrics(truth, text)
            measured.append(
                {
                    "name": name,
                    **scores,
                    "complete": source.text_source.status == "complete",
                    "ok": source.text_source.status == "complete"
                    and (
                        name not in ("clean", "mild", "upside-down")
                        or (scores["cer"] <= MAX_CER and scores["word_recall"] >= MIN_WORD_RECALL)
                    ),
                }
            )
    ok = (
        all(item["ok"] for item in measured)
        and classes["native"]["class"] == "native"
        and all(classes[name]["class"] == "scanned" for name, _ in SCENARIOS)
    )
    return {
        "tool": "eval_ocr",
        "thresholds": {"max_cer": MAX_CER, "min_word_recall": MIN_WORD_RECALL},
        "scenarios": measured,
        "page_classes": classes,
        "ok": ok,
    }


def main():
    result = evaluate()
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
