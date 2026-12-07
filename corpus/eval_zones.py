"""Evaluate zone recognition (#9) against the test pack truth: registration and location.

Scenario truth comes from the pack labels and the scan simulation: the form sheet must
register (digitally and under simulated scans), while the text and code sheets passed
through the form profile must be rejected before any zone is evaluated. Zone polygons are
compared with ``Distortion.map`` of the labeled boxes, and zone values are compared exactly
on digital pages.

Usage: python -m corpus.eval_zones [OUTPUT_DIR]  (default: a temporary directory)
"""

import argparse
import io
import json
import math
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path

import pikepdf

from corpus.scansim import Distortion, simulate
from corpus.testpack import PAGE_H, PAGE_W, build
from iceshelf_capture.models_observation import ObservationSet
from iceshelf_capture.models_recognition import load_profile
from iceshelf_capture.recognition import recognize_pdf

PROFILE_PATH = Path(__file__).resolve().parent / "profiles" / "testpack-form.json"
FORM_SHEET = 4  # 1 separator, 2 codes-matrix, 3 codes-linear, 4 form, 5 text
WRONG_SHEETS = (5, 2, 3)  # text sheet first, then the two code sheets
# A wrong template must be rejected on a plain shifted, slightly skewed scan as well.
WRONG_SCAN = Distortion(shift=(8.0, 10.0), skew_degrees=1.5)
HARSH_SCAN = Distortion(
    skew_degrees=3.0,
    shift=(6.0, -4.0),
    blur_radius=0.8,
    noise_amplitude=24.0,
    contrast=0.85,
    jpeg_quality=70,
)
SCANS = (
    ("scan-shift", Distortion(shift=(8.0, 10.0))),
    ("scan-skew3", Distortion(skew_degrees=3.0)),
    ("scan-upside-down", Distortion(upside_down=True, skew_degrees=-2.0)),
    ("scan-harsh", HARSH_SCAN),
)
# Zone polygons this far from the labeled truth still count as correctly located.
ZONE_TOLERANCE_PT = 3.0


def _write_new(path: Path, data: bytes) -> None:
    """Write a scenario PDF only when nothing exists at ``path`` yet; never overwrite.

    ``xb`` maps to O_CREAT | O_EXCL, which also fails for an existing symlink (even a
    dangling one), so a stray file or link in the output directory can never be
    overwritten or followed.
    """
    with open(path, "xb") as stream:
        stream.write(data)


def _single_page(data: bytes, number: int) -> bytes:
    """A fresh one-page PDF holding page ``number`` of ``data``; nothing is overwritten."""
    with pikepdf.open(io.BytesIO(data)) as pdf:
        for index in reversed(range(len(pdf.pages))):
            if index != number - 1:
                del pdf.pages[index]
        output = io.BytesIO()
        pdf.save(output, deterministic_id=True)
    return output.getvalue()


def _corners(box: tuple[float, float, float, float]) -> tuple[tuple[float, float], ...]:
    """Template box corners in the order ``registration.Similarity.map_box`` emits."""
    x0, y0, x1, y1 = box
    return ((x0, y0), (x1, y0), (x1, y1), (x0, y1))


def _registration(result: ObservationSet):
    registrations = [item for item in result.observations if item.kind == "registration"]
    assert len(registrations) == 1, "one registration observation per page"
    return registrations[0]


def _zones(result: ObservationSet) -> dict[str, object]:
    return {
        item.engine.parameters["zone"]: item
        for item in result.observations
        if item.kind == "zone_text"
    }


def _zone_errors(observation, truth_box: tuple[float, float, float, float], distortion) -> float:
    """The maximum corner distance between the mapped polygon and the simulated truth."""
    expected = [distortion.map(point, (PAGE_W, PAGE_H)) for point in _corners(truth_box)]
    return max(
        math.dist(found, want) for found, want in zip(observation.location, expected, strict=True)
    )


def _scenario(name: str, sheet: int, distortion: Distortion | None, truth: str) -> dict:
    """One scenario descriptor; ``distortion`` None means the digital sheet."""
    return {
        "name": name,
        "sheet": sheet,
        "distortion": distortion,
        "digital": distortion is None,
        "truth": truth,
        "harsh": distortion == HARSH_SCAN,
    }


def _scenarios() -> tuple[dict, ...]:
    scenarios = [_scenario("digital-form", FORM_SHEET, None, "accepted")]
    for name, distortion in SCANS:
        scenarios.append(_scenario(name, FORM_SHEET, distortion, "accepted"))
    for sheet in WRONG_SHEETS:
        kind = {5: "text", 2: "codes-matrix", 3: "codes-linear"}[sheet]
        scenarios.append(_scenario(f"wrong-{kind}-digital", sheet, None, "rejected"))
        scenarios.append(_scenario(f"wrong-{kind}-scan", sheet, WRONG_SCAN, "rejected"))
    return tuple(scenarios)


def _measure(result: ObservationSet, labels_sheet, scenario: dict) -> dict:
    """The metrics of one scenario against its truth, including an ``ok`` verdict."""
    registration = _registration(result)
    zones = _zones(result)
    measured = {
        "name": scenario["name"],
        "truth": scenario["truth"],
        "harsh": scenario["harsh"],
        "registration": "accepted" if registration.value == "matched" else "rejected",
        "review": list(registration.review),
    }
    ok = measured["registration"] == measured["truth"]
    if measured["truth"] == "rejected":
        measured["zone_observations"] = len(zones)
        ok = ok and not zones and bool(registration.review)
    else:
        errors, values = {}, {}
        for zone in labels_sheet.zones:
            observation = zones.get(zone.name)
            if observation is None:
                ok = False
                continue
            errors[zone.name] = round(
                _zone_errors(
                    observation,
                    zone.box,
                    scenario["distortion"] or Distortion(),
                ),
                2,
            )
            if scenario["digital"]:
                values[zone.name] = observation.value == zone.value
                ok = ok and values[zone.name]
            else:
                ok = ok and observation.value is None
            ok = ok and errors[zone.name] <= ZONE_TOLERANCE_PT
        measured["zone_location_error_pt"] = errors
        measured["zone_values_exact"] = values if scenario["digital"] else None
        ok = ok and len(errors) == len(labels_sheet.zones)
    measured["ok"] = bool(ok)
    return measured


def evaluate(output_dir: Path | None = None) -> dict:
    """Run every scenario and return the metrics; input PDFs live in a scratch directory."""
    if output_dir is None:
        with tempfile.TemporaryDirectory(prefix=".eval-zones-") as directory:
            return evaluate(Path(directory))
    data, labels = build()
    profile = load_profile(PROFILE_PATH)
    scenarios = _scenarios()
    pages = {sheet: _single_page(data, sheet) for sheet in {FORM_SHEET, *WRONG_SHEETS}}
    scratch = output_dir
    measured = []
    for scenario in scenarios:
        sheet = scenario["sheet"]
        source = pages[sheet]
        if scenario["digital"]:
            rendered = source
        else:
            rendered = simulate(source, [scenario["distortion"]])
        path = scratch / f"{scenario['name']}.pdf"
        _write_new(path, rendered)
        result = recognize_pdf(path, profile)
        measured.append(_measure(result, labels.sheets[sheet - 1], scenario))
    wrong_accepts = [
        item["name"]
        for item in measured
        if item["truth"] == "rejected"
        and item["ok"] is False
        and item["registration"] == "accepted"
    ]
    wrong_rejects = [
        item["name"]
        for item in measured
        if item["truth"] == "accepted"
        and item["ok"] is False
        and item["registration"] == "rejected"
    ]
    errors = [
        error for item in measured for error in (item.get("zone_location_error_pt") or {}).values()
    ]
    return {
        "tool": "eval_zones",
        "profile": {"name": profile.name, "revision": profile.revision},
        "zone_tolerance_pt": ZONE_TOLERANCE_PT,
        "scenarios": measured,
        "summary": {
            "scenarios": len(measured),
            "ok": sum(1 for item in measured if item["ok"]),
            "wrong_accepts": wrong_accepts,
            "wrong_rejects": wrong_rejects,
            "max_zone_error_pt": round(max(errors), 2) if errors else None,
        },
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Evaluate zone recognition against the pack.")
    parser.add_argument("output_dir", nargs="?", type=Path, default=None)
    args = parser.parse_args(argv)
    metrics = evaluate(args.output_dir)
    print(json.dumps(metrics, indent=1, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
