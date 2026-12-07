"""Synthetic fixtures and real-process Apply helpers for resume tests."""

import json
import os
import subprocess
import sys
from pathlib import Path

from batch_helpers import make_input, make_plan
from test_processing import independent_contents

from iceshelf_capture.planning import create_plan
from iceshelf_capture.publication import sha256

LAUNCHER = Path(__file__).with_name("resume_launcher.py")


def setup_run(tmp_path, schema):
    paths = [make_input(tmp_path / "a.pdf", "A")]
    if schema == 1:
        plan = create_plan(paths[0], ((2, 90),))
        expected = {"result.pdf": (["BATCH A PAGE 1", "BATCH A PAGE 2"], [0, 90])}
    elif schema == 2:
        plan = create_plan(paths[0], order=(2, 1))
        expected = {"result.pdf": (["BATCH A PAGE 2", "BATCH A PAGE 1"], [0, 0])}
    else:
        paths.append(make_input(tmp_path / "b.pdf", "B"))
        plan = make_plan(
            paths,
            [
                [(2, 2, 90, False), (1, 1, 0, False), (2, 2, 180, True)],
                [(1, 2, 0, False), (2, 1, 0, False)],
            ],
        )
        expected = {
            "result-1.pdf": (["BATCH B PAGE 2", "BATCH A PAGE 1", "BATCH B PAGE 2"], [90, 0, 180]),
            "result-2.pdf": (["BATCH A PAGE 2", "BATCH B PAGE 1"], [0, 0]),
        }
    plan_path = tmp_path / "selected.json"
    plan_path.write_text(plan.model_dump_json())
    return paths, plan_path, tmp_path / "out", expected


def cli(paths, plan, out, *, fault=None, resume=False, mode=None, authorized=True):
    env = dict(os.environ)
    env.pop("ICESHELF_CAPTURE_FAULT_POINT", None)
    if fault:
        env["ICESHELF_CAPTURE_FAULT_POINT"] = fault
    command = [sys.executable]
    command += (
        [str(LAUNCHER)] if authorized else ["-c", "from iceshelf_capture.cli import app; app()"]
    )
    command += [
        "apply",
        str(plan),
        "--output-dir",
        str(out),
        "--isolation",
        mode or env.get("ICESHELF_CAPTURE_TEST_ISOLATION", "limits-only"),
    ]
    for path in paths:
        command += ["--input", str(path)]
    if resume:
        command.append("--resume")
    return subprocess.run(command, env=env, capture_output=True, text=True, timeout=60)


def assert_complete(out, expected):
    receipt = json.loads((out / "COMPLETE").read_bytes())
    manifest = json.loads((out / "manifest.json").read_bytes())
    assert receipt["manifest_sha256"] == sha256((out / "manifest.json").read_bytes())
    assert receipt["plan_digest"] == manifest["plan_digest"]
    if "outputs" in manifest:
        assert [(o["file_name"], o["sha256"]) for o in manifest["outputs"]] == [
            (o["file_name"], o["sha256"]) for o in receipt["outputs"]
        ]
        hashes = {o["file_name"]: o["sha256"] for o in manifest["outputs"]}
    else:
        assert receipt["output_sha256"] == manifest["output_sha256"]
        hashes = {"result.pdf": manifest["output_sha256"]}
    for name, (texts, rotations) in expected.items():
        assert hashes[name] == sha256((out / name).read_bytes())
        actual_texts, actual_rotations = independent_contents(out / name)
        assert [t.strip() for t in actual_texts] == texts
        assert actual_rotations == rotations
    return manifest


def snapshot(out):
    return {str(p.relative_to(out)): p.read_bytes() for p in out.rglob("*") if p.is_file()}
