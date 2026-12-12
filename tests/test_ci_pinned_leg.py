"""The lowest admitted pypdfium2 keeps a pinned fresh installation in core-checks (#206, #30)."""

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from iceshelf_capture.native_raster import pdfium_build
from tests.ci_workflow_helpers import command, position, steps

FRESH = "Fresh installations on the supported floor and current Python"
PINNED_LEG = "Fresh installation pinned to pypdfium2 5.14.0 (PDFium 156, pdfium-binaries)"


def named(found: list[list[str]], name: str) -> int:
    return position(found, lambda step: step[0] == f"      - name: {name}")


def pinned_leg() -> list[str]:
    found = steps("core-checks")
    step = found[named(found, PINNED_LEG)]
    assert "        shell: bash" in step
    return (command(step) or "").splitlines()


def test_the_pinned_leg_follows_the_fresh_installations_in_core_checks():
    found = steps("core-checks")
    assert named(found, PINNED_LEG) == named(found, FRESH) + 1
    assert named(found, PINNED_LEG) > position(found, lambda step: command(step) == "uv build")


def test_the_pinned_leg_installs_the_wheel_with_pypdfium2_5_14_0_on_python_3_14():
    assert pinned_leg()[:4] == [
        'cd "$RUNNER_TEMP/capture-smoke"',
        'env="$RUNNER_TEMP/capture-native-pypdfium2-5.14.0"',
        'uv venv "$env" --python 3.14',
        'uv pip install --python "$env/bin/python" "$GITHUB_WORKSPACE"/dist/*.whl'
        " pypdfium2==5.14.0",
    ]


def test_the_pinned_leg_checks_the_pin_before_and_after_the_strict_examples():
    leg = pinned_leg()

    def at(fragment: str) -> int:
        matches = [index for index, line in enumerate(leg) if fragment in line]
        assert len(matches) == 1, fragment
        return matches[0]

    smoke = at("examples/native_smoke.py")
    order = [at("version('pypdfium2')"), at("PDFIUM_INFO"), smoke, at("json.load")]
    order += [at("examples/neutral_consumer.py"), at("examples/error_report_smoke.py")]
    assert order == sorted(order)
    assert leg[smoke].endswith(" sample.pdf --ocr eng \\") and "--isolation" not in "\n".join(leg)
    assert "test -s host-5.14.0/job/run/COMPLETE" in leg


def fake_pypdfium2(root: Path, release: str, tag: tuple[int, ...], origin: str) -> dict:
    """Metadata and ``PDFIUM_INFO`` of a stand-in, and the native_smoke record it would give."""
    info = root / f"pypdfium2-{release}.dist-info"
    info.mkdir(parents=True)
    (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: pypdfium2\nVersion: {release}\n")
    (root / "pypdfium2").mkdir()
    (root / "pypdfium2" / "__init__.py").write_text("")
    fields = {"api_tag": tag, "n_commits": 0, "hash": None, "flags": (), "origin": origin}
    (root / "pypdfium2" / "version.py").write_text(
        f"from types import SimpleNamespace\nPDFIUM_INFO = SimpleNamespace(**{fields!r})\n"
    )
    version, build = pdfium_build(SimpleNamespace(**fields))
    ink = {"name": "pdfium", "version": version, "parameters": build}
    return {"packages": {"pypdfium2": release}, "engines": {"ink": ink}}


@pytest.mark.parametrize(
    "release,tag,origin,passes",
    [
        ("5.14.0", (156, 0, 8076, 0), "pdfium-binaries", (True, True, True)),
        ("5.15.2", (159, 0, 8149, 0), "sourcebuild-toolchained", (False, False, False)),
        ("5.14.0", (156, 0, 8076, 0), "sourcebuild-toolchained", (True, False, False)),
        ("5.14.0", (159, 0, 8149, 0), "pdfium-binaries", (True, False, False)),
    ],
)
def test_the_pinned_leg_accepts_only_5_14_0_with_pdfium_156_from_pdfium_binaries(
    tmp_path, release, tag, origin, passes
):
    """Run the leg's three checks as written against a stand-in found before the real package."""
    record = fake_pypdfium2(tmp_path / "site", release, tag, origin)
    checks = [line for line in pinned_leg() if line.startswith('"$env/bin/python" -c ')]
    assert len(checks) == 3
    (tmp_path / shlex.split(checks[2])[-1]).write_text(json.dumps(record))
    outcomes = []
    for check in checks:
        script = check.replace('"$env/bin/python"', shlex.quote(sys.executable), 1)
        done = subprocess.run(
            ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
            cwd=tmp_path,
            env={"PATH": os.environ["PATH"], "PYTHONPATH": str(tmp_path / "site")},
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert done.returncode == 0 or "AssertionError" in done.stderr, done.stderr
        outcomes.append(done.returncode == 0)
    assert tuple(outcomes) == passes
