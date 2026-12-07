"""The CI workflow keeps its probe order, its scope rule, and its job contract (ADR 0002, #98).

The workflow is read as text: the dev environment carries no YAML parser, and the file keeps a
plain two-space layout. A restructured file fails these tests instead of passing unseen.
"""

import ast
import json
import os
import re
import shlex
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

from iceshelf_capture.native_raster import pdfium_build

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
PREFLIGHT = "scripts/isolation-preflight.sh"
STEP_KEY = r"^(?:      - |        ){}:"


def job(name: str) -> list[str]:
    lines = WORKFLOW.read_text().splitlines()
    start = lines.index(f"  {name}:")
    end = next((i for i in range(start + 1, len(lines)) if re.match(r"  \S", lines[i])), len(lines))
    return lines[start + 1 : end]


def steps(name: str) -> list[list[str]]:
    body = job(name)
    found: list[list[str]] = []
    for line in body[body.index("    steps:") + 1 :]:
        if line.startswith("      - "):
            found.append([line])
        elif found:
            found[-1].append(line)
    return found


def has_key(step: list[str], key: str) -> bool:
    return any(re.match(STEP_KEY.format(re.escape(key)), line) for line in step)


def command(step: list[str]) -> str | None:
    """The step's ``run`` value: one line, or the dedented block of ``run: |`` or ``run: >-``."""
    for index, line in enumerate(step):
        match = re.match(r"^(?:      - |        )run: (.*)$", line)
        if match is None:
            continue
        if match.group(1) not in ("|", ">-"):
            return match.group(1)
        block = []
        for following in step[index + 1 :]:
            if following.strip() and not following.startswith(" " * 10):
                break
            block.append(following)
        return textwrap.dedent("\n".join(block)) + "\n"
    return None


def position(found: list[list[str]], predicate) -> int:
    matches = [index for index, step in enumerate(found) if predicate(step)]
    assert len(matches) == 1, matches
    return matches[0]


# --- the strict suite is bound to a probe of its own runner ---------------------------------


def test_core_probes_its_own_runner_before_it_installs_anything():
    found = steps("core")
    probe = position(found, lambda step: command(step) == PREFLIGHT)
    assert probe == 1 and any("actions/checkout@" in line for line in found[0])
    uses_uv = [
        index
        for index, step in enumerate(found)
        if any("setup-uv@" in line for line in step) or "uv " in (command(step) or "")
    ]
    assert uses_uv and min(uses_uv) > probe


def test_no_core_step_runs_after_a_failed_probe():
    """Without ``if`` or ``continue-on-error`` a failed step ends the job's remaining steps."""
    for step in steps("core"):
        assert not has_key(step, "if"), step[0]
        assert not has_key(step, "continue-on-error"), step[0]


def test_core_and_the_separate_check_run_the_same_script():
    position(steps("isolation-preflight"), lambda step: command(step) == PREFLIGHT)
    assert (ROOT / PREFLIGHT).is_file() and os.access(ROOT / PREFLIGHT, os.X_OK)


def test_a_probe_that_cannot_build_the_sandbox_exits_nonzero(tmp_path):
    """Controlled failure: a bubblewrap stand-in that answers its version and nothing else."""
    stub = tmp_path / "bwrap"
    stub.write_text(
        '#!/bin/sh\n[ "$1" = --version ] && { echo "bubblewrap 0.0.0-stub"; exit 0; }\n'
        'echo "stub: no namespaces" >&2\nexit 1\n'
    )
    stub.chmod(0o755)
    result = subprocess.run(
        [str(ROOT / PREFLIGHT)],
        env={**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "bwrap: bubblewrap 0.0.0-stub" in result.stdout
    assert "FAIL bwrap namespaces: stub: no namespaces" in result.stdout
    assert "FAIL network denied" in result.stdout


# --- the required checks keep their names and their protective rules ------------------------


def job_names(workflow: Path) -> set[str]:
    lines = workflow.read_text().splitlines()
    jobs = lines[lines.index("jobs:") + 1 :]
    return {line.strip().removesuffix(":") for line in jobs if re.fullmatch(r"  [\w-]+:", line)}


def test_the_required_jobs_keep_their_names():
    """The branch rule requires four contexts by job name; a renamed job leaves its check absent."""
    assert {"scope", "core", "isolation-preflight"} <= job_names(WORKFLOW)
    assert job_names(WORKFLOW.with_name("docs.yml")) == {"docs"}
    assert job_names(WORKFLOW) == {
        "scope",
        "fast",
        "core",
        "isolation-preflight",
        "isolation-container",
    }


def test_a_failed_scope_job_still_runs_core():
    conditions = [line.strip() for line in job("core") if line.startswith("    if:")]
    assert conditions == [
        "if: ${{ !cancelled() && (needs.scope.result != 'success' "
        "|| needs.scope.outputs.code == 'true') }}"
    ]


def test_the_core_queue_is_unchanged():
    body = job("core")
    start = body.index("    concurrency:")
    assert body[start + 1 : start + 4] == [
        "      group: capture-ci-core",
        "      cancel-in-progress: false",
        "      queue: max",
    ]
    assert "      ICESHELF_CAPTURE_TEST_ISOLATION: strict" in body


# --- the scope rule, run as the workflow runs it --------------------------------------------

GIT_ENV = {
    "PATH": os.environ["PATH"],
    "HOME": "/nonexistent",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.test",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.test",
}
TRACKED = (
    "docs/a.md",
    "openwiki/p.md",
    "src/x.py",
    "tests/t.py",
    "examples/e.py",
    "deploy/d.conf",
    "README.md",
)


def git(repo: Path, *arguments: str) -> str:
    done = subprocess.run(
        ["git", *arguments], cwd=repo, env=GIT_ENV, check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


def commit(repo: Path, message: str) -> str:
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--allow-empty", "-m", message)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    for name in TRACKED:
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text("base\n")
    commit(path, "base")
    return path


def scope(repo: Path, base: str) -> str:
    """Run the scope step's script as GitHub runs a ``shell: bash`` step."""
    diff = steps("scope")[position(steps("scope"), lambda step: has_key(step, "id"))]
    assert "        shell: bash" in diff
    text = command(diff)
    assert text is not None
    script = repo.parent / "scope.sh"
    script.write_text(text)
    output = repo.parent / "github_output"
    output.write_text("")
    subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", str(script)],
        cwd=repo,
        env={**GIT_ENV, "BASE": base, "GITHUB_OUTPUT": str(output)},
        check=True,
        capture_output=True,
    )
    return output.read_text().strip()


def write(repo: Path, *names: str) -> None:
    for name in names:
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text("changed\n")


@pytest.mark.parametrize(
    "names",
    [
        ("docs/a.md",),
        ("docs/new/deep.md",),
        ("docs/a.md", "docs/new/deep.md"),
    ],
)
def test_documentation_changes_skip_core(repo, names):
    base = git(repo, "rev-parse", "HEAD")
    write(repo, *names)
    commit(repo, "change")
    assert scope(repo, base) == "code=false"


@pytest.mark.parametrize(
    "names",
    [
        ("src/x.py",),
        ("tests/t.py",),
        ("examples/e.py",),
        ("deploy/d.conf",),
        ("README.md",),
        (".github/workflows/ci.yml",),
        ("scripts/check.sh",),
        ("unknown/new.bin",),
        ("docsx/lookalike.md",),
        ("docs",),
        ("docs/a.md", "src/x.py"),
        ("openwiki/p.md",),
        ("docs/a.md", "openwiki/p.md"),
    ],
)
def test_code_and_unknown_paths_run_core(repo, names):
    base = git(repo, "rev-parse", "HEAD")
    if "docs" in names:
        git(repo, "rm", "-rq", "docs")
    write(repo, *names)
    commit(repo, "change")
    assert scope(repo, base) == "code=true"


@pytest.mark.parametrize(
    "source,target,expected",
    [
        ("src/x.py", "docs/x.py", "code=true"),
        ("docs/a.md", "src/a.md", "code=true"),
        ("docs/a.md", "docs/b.md", "code=false"),
        ("docs/a.md", "openwiki/a.md", "code=true"),
    ],
)
def test_a_move_counts_on_both_sides(repo, source, target, expected):
    base = git(repo, "rev-parse", "HEAD")
    git(repo, "mv", source, target)
    commit(repo, "move")
    assert scope(repo, base) == expected


@pytest.mark.parametrize("name,expected", [("docs/a.md", "code=false"), ("src/x.py", "code=true")])
def test_a_deletion_counts_by_its_path(repo, name, expected):
    base = git(repo, "rev-parse", "HEAD")
    git(repo, "rm", "-q", name)
    commit(repo, "delete")
    assert scope(repo, base) == expected


@pytest.mark.parametrize("base", ["", "0" * 40, "f" * 40, "not-a-revision"])
def test_an_unknown_or_unusable_base_runs_core(repo, base):
    write(repo, "docs/a.md")
    commit(repo, "docs only")
    assert scope(repo, base) == "code=true"


def test_an_empty_diff_runs_core(repo):
    assert scope(repo, git(repo, "rev-parse", "HEAD")) == "code=true"


# --- the fast job is a signal of its own, not a fifth gate ----------------------------------


def fast_selection() -> list[str]:
    found = steps("fast")
    listed = found[position(found, lambda step: "pytest" in (command(step) or ""))]
    return re.findall(r"tests/[\w/.-]+\.py(?:::\w+)?", command(listed) or "")


def test_the_fast_job_depends_on_no_other_job_and_keeps_its_own_group():
    body = job("fast")
    assert not any(line.startswith("    needs:") for line in body)
    assert not any(line.startswith("    if:") for line in body)
    start = body.index("    concurrency:")
    group = body[start + 1].strip()
    assert group.startswith("group: capture-ci-fast-") and "capture-ci-core" not in group
    assert "ICESHELF_CAPTURE_TEST_ISOLATION" not in "\n".join(body)


def test_every_fast_selection_names_an_existing_test():
    selection = fast_selection()
    assert "tests/test_ci_workflow.py" in selection and len(selection) >= 3
    for node in selection:
        path, _, name = node.partition("::")
        tree = ast.parse((ROOT / path).read_text())
        functions = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
        assert any(f.startswith("test_") for f in functions), path
        assert not name or name in functions, node


# --- the lowest admitted pypdfium2 keeps a pinned fresh installation (#206) -----------------

FRESH = "Fresh installations on the supported floor and current Python"
PINNED_LEG = "Fresh installation pinned to pypdfium2 5.14.0 (PDFium 156, pdfium-binaries)"


def named(found: list[list[str]], name: str) -> int:
    return position(found, lambda step: step[0] == f"      - name: {name}")


def pinned_leg() -> list[str]:
    found = steps("core")
    step = found[named(found, PINNED_LEG)]
    assert "        shell: bash" in step
    return (command(step) or "").splitlines()


def test_the_pinned_leg_follows_the_fresh_installations_in_core():
    found = steps("core")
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


# --- actions are pinned and no job keeps the checkout token ---------------------------------

WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.yml"))


def test_every_action_is_pinned_to_a_commit_with_its_version():
    """A tag can move; a full commit SHA cannot. Dependabot reads the version comment."""
    pinned = r"- uses: [\w.-]+/[\w.-]+@[0-9a-f]{40} # v\d+\.\d+\.\d+"
    assert len(WORKFLOWS) == 2
    for workflow in WORKFLOWS:
        used = [line.strip() for line in workflow.read_text().splitlines() if "uses:" in line]
        assert used, workflow.name
        for line in used:
            assert re.fullmatch(pinned, line), f"{workflow.name}: {line}"


def test_no_job_keeps_the_checkout_credentials():
    for workflow in WORKFLOWS:
        lines = workflow.read_text().splitlines()
        checkouts = [i for i, line in enumerate(lines) if "uses: actions/checkout@" in line]
        assert checkouts, workflow.name
        for index in checkouts:
            options = [line.strip() for line in lines[index + 1 : index + 4]]
            assert options[0] == "with:", f"{workflow.name}:{index + 1}"
            assert "persist-credentials: false" in options, f"{workflow.name}:{index + 1}"
