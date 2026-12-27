"""The hand-over wheel comes from pinned tools, and CI prints the digest to compare (#78)."""

import os
import re
import subprocess
import tomllib

import pytest

from tests.ci_workflow_helpers import NOT_A_DRAFT, ROOT, WORKFLOW, command, job, steps

SCRIPT = ROOT / "scripts" / "build-handoff-wheel.sh"
BACKEND = ROOT / "scripts" / "build-backend.txt"
REQUIREMENT = re.compile(r"([a-z0-9-]+)==([0-9][0-9.]*)((?: --hash=sha256:[0-9a-f]{64})+)")
NAME = "iceshelf_capture-1.0-py3-none-any.whl"

UV = """#!/usr/bin/env bash
set -eu
if [ "$1" = --version ]; then echo "uv ${FAKE_UV_VERSION:-0.12.23}"; exit; fi
printf '%s\\n' "$SOURCE_DATE_EPOCH $*" >> "$FAKE_LOG"
mkdir dist
printf wheel > "dist/$FAKE_NAME"
if [ -n "${FAKE_DRIFT:-}" ]; then pwd >> "dist/$FAKE_NAME"; fi
"""


def pinned(text: str) -> dict[str, str]:
    """Package and version of a hash-pinned requirements file; anything else is an error."""
    lines = [line.partition("#")[0] for line in text.splitlines()]
    entries = " ".join("\n".join(lines).replace("\\\n", " ").split(" ")).splitlines()
    found = {}
    for entry in filter(None, (" ".join(entry.split()) for entry in entries)):
        match = REQUIREMENT.fullmatch(entry)
        assert match, f"not pinned with a version and a hash: {entry}"
        found[match[1]] = match[2]
    return found


def test_every_package_of_the_build_backend_is_pinned_with_a_hash():
    packages = pinned(BACKEND.read_text())
    # hatchling 1.33.0 and all that it needs on Python 3.12.
    assert set(packages) == {
        "hatchling",
        "packaging",
        "pathspec",
        "pluggy",
        "tomlkit",
        "trove-classifiers",
    }
    build = tomllib.loads((ROOT / "pyproject.toml").read_text())["build-system"]["requires"]
    assert [re.match(r"[a-z-]+", requirement)[0] for requirement in build] == ["hatchling"]


@pytest.mark.parametrize("entry", ["pluggy==1.7.0", "pluggy>=1.7 --hash=sha256:" + "a" * 64])
def test_a_package_without_a_version_or_hash_is_an_error(entry):
    with pytest.raises(AssertionError, match="not pinned"):
        pinned(BACKEND.read_text() + entry + "\n")


@pytest.fixture
def build(tmp_path):
    """Run the script for HEAD with a stand-in for uv."""
    tools, output, log = tmp_path / "tools", tmp_path / "output", tmp_path / "log"
    tools.mkdir()
    output.mkdir()
    (tools / "uv").write_text(UV)
    (tools / "uv").chmod(0o755)

    def run(**environment):
        result = subprocess.run(
            [SCRIPT, "HEAD", output],
            env={
                **os.environ,
                "PATH": f"{tools}:{os.environ['PATH']}",
                "FAKE_LOG": str(log),
                "FAKE_NAME": NAME,
                **environment,
            },
            capture_output=True,
            text=True,
        )
        return result, output, log.read_text().splitlines()

    return run


def test_the_script_builds_twice_with_the_pinned_tools(build):
    result, output, calls = build()
    assert result.returncode == 0, result.stderr
    assert [path.name for path in output.iterdir()] == [NAME]
    assert re.fullmatch(rf"[0-9a-f]{{64}}  {re.escape(str(output / NAME))}\n", result.stdout)
    assert len(calls) == 2 and calls[0] == calls[1]
    epoch = subprocess.check_output(["git", "show", "-s", "--format=%ct", "HEAD"], cwd=ROOT)
    assert calls[0].startswith(epoch.decode().strip() + " build --wheel ")
    for option in ("--require-hashes", "--managed-python", "--python 3.12.13", "--no-config"):
        assert option in calls[0]
    assert "uv 0.12.23, Python 3.12.13" in result.stderr and "warning" not in result.stderr


def test_the_script_fails_when_the_two_builds_differ(build):
    result, output, _ = build(FAKE_DRIFT="1")
    assert result.returncode != 0 and result.stdout == ""
    assert list(output.iterdir()) == []


def test_another_uv_version_is_named(build):
    result, _, _ = build(FAKE_UV_VERSION="0.14.0")
    assert result.returncode == 0
    assert "warning: uv 0.14.0 is installed; the named build uses uv 0.12.23" in result.stderr


def _commit(repo, message):
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", *identity, "-c", "commit.gpgsign=false", "commit", "-qm", message],
        cwd=repo,
        check=True,
    )


def test_the_build_backend_comes_from_the_requested_commit(tmp_path):
    """The checkout may be at another commit; one before #78 names no backend of its own."""
    repo, tools = tmp_path / "repo", tmp_path / "tools"
    scripts = repo / "scripts"
    scripts.mkdir(parents=True)
    tools.mkdir()
    (tools / "uv").write_text(
        UV.replace("mkdir dist", 'cat ../build-backend.txt >> "$FAKE_LOG"\nmkdir dist')
    )
    (tools / "uv").chmod(0o755)
    (scripts / SCRIPT.name).write_bytes(SCRIPT.read_bytes())
    (scripts / SCRIPT.name).chmod(0o755)
    subprocess.run(["git", "init", "-q", repo], check=True)
    _commit(repo, "before #78")
    for backend in ("requested", "newer"):
        (scripts / BACKEND.name).write_text(f"backend {backend}\n")
        _commit(repo, backend)
    (scripts / BACKEND.name).write_text("backend uncommitted\n")
    for commit, backend in (("HEAD~1", "requested"), ("HEAD", "newer"), ("HEAD~2", "uncommitted")):
        output, log = tmp_path / f"output-{backend}", tmp_path / f"log-{backend}"
        output.mkdir()
        result = subprocess.run(
            [scripts / SCRIPT.name, commit, output],
            env={
                **os.environ,
                "PATH": f"{tools}:{os.environ['PATH']}",
                "FAKE_LOG": str(log),
                "FAKE_NAME": NAME,
            },
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr
        used = [line for line in log.read_text().splitlines() if line.startswith("backend ")]
        assert used == [f"backend {backend}"] * 2
        assert ("names no build backend" in result.stderr) == (backend == "uncommitted")


def test_the_job_prints_the_digest_of_the_pushed_commit_and_uploads_nothing():
    body, found = job("handoff-wheel"), steps("handoff-wheel")
    # Every commit on main gets a digest, also one that only changes documentation: the commit
    # time is part of the wheel. So the job does not wait for scope.
    assert [line.strip() for line in body if re.match(r"    (needs|if|permissions):", line)] == [
        f"if: {NOT_A_DRAFT}"
    ]
    text = "\n".join(body)
    commit = "${{ github.event.pull_request.head.sha || github.sha }}"
    assert text.count(commit) == 2  # the checkout and the build
    assert len(re.findall(r"uses: ", text)) == 2 and "upload" not in text
    assert "secrets." not in text and "github.token" not in text
    script = SCRIPT.read_text()
    uv = re.search(r"^uv_version=(.*)$", script, re.M)[1]
    assert f'version: "{uv}"' in text
    run = command(found[-1])
    assert 'scripts/build-handoff-wheel.sh "$COMMIT"' in run
    assert "GITHUB_STEP_SUMMARY" in run and "sha256" in run
    permissions = WORKFLOW.read_text().split("\npermissions:\n")[1].split("\n\n")[0]
    assert permissions == "  contents: read"


def test_the_summary_names_commit_file_and_digest(tmp_path):
    (tmp_path / "scripts").mkdir()
    fake = tmp_path / "scripts" / "build-handoff-wheel.sh"
    fake.write_text(f'#!/bin/sh\necho "{"a" * 64}  $2/{NAME}"\n')
    fake.chmod(0o755)
    summary = tmp_path / "summary"
    subprocess.run(
        ["bash", "-eo", "pipefail", "-c", command(steps("handoff-wheel")[-1])],
        cwd=tmp_path,
        env={
            **os.environ,
            "COMMIT": "c" * 40,
            "RUNNER_TEMP": str(tmp_path),
            "GITHUB_STEP_SUMMARY": str(summary),
        },
        check=True,
    )
    text = summary.read_text()
    assert "c" * 40 in text and f"`{NAME}`" in text and "a" * 64 in text
    fake.write_text("#!/bin/sh\nexit 1\n")
    broken = subprocess.run(
        ["bash", "-eo", "pipefail", "-c", command(steps("handoff-wheel")[-1])],
        cwd=tmp_path,
        env={
            **os.environ,
            "COMMIT": "c" * 40,
            "RUNNER_TEMP": str(tmp_path / "second"),
            "GITHUB_STEP_SUMMARY": str(summary),
        },
    )
    assert broken.returncode != 0 and summary.read_text() == text
