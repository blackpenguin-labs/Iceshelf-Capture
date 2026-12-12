"""The CI workflow keeps its probe order, its scope rule, and its job contract (ADR 0002, #98).

Every job runs on a GitHub-hosted runner (ADR 0006), provisions and probes its own VM before the
strict suite, and keeps its pinned actions. The workflow is read as text through
tests/ci_workflow_helpers.py.
"""

import ast
import os
import re
import subprocess
from pathlib import Path

import pytest

from tests.ci_workflow_helpers import (
    ROOT,
    WORKFLOW,
    command,
    has_key,
    job,
    job_names,
    position,
    steps,
)

PREFLIGHT = "scripts/isolation-preflight.sh"
PROVISION = "scripts/ci-install-isolation.sh"
HOSTED = "ubuntu-24.04"


# --- the strict suite is bound to a probe of its own runner ---------------------------------


def test_core_probes_its_own_runner_after_provisioning_and_before_uv():
    """Checkout, provisioning, probe: nothing from uv, Python, or the lock runs before the probe."""
    found = steps("core")
    provision = position(found, lambda step: command(step) == PROVISION)
    probe = position(found, lambda step: command(step) == PREFLIGHT)
    assert (provision, probe) == (1, 2) and any("actions/checkout@" in line for line in found[0])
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


def test_core_and_the_separate_check_provision_and_probe_with_the_same_scripts():
    found = steps("isolation-preflight")
    provision = position(found, lambda step: command(step) == PROVISION)
    assert position(found, lambda step: command(step) == PREFLIGHT) == provision + 1
    for script in (PROVISION, PREFLIGHT):
        assert (ROOT / script).is_file() and os.access(ROOT / script, os.X_OK)


def test_provisioning_grants_user_namespaces_to_bubblewrap_only():
    """ADR 0002: the packages, one AppArmor profile attached to /usr/bin/bwrap, no sysctl."""
    lines = [line for line in (ROOT / PROVISION).read_text().splitlines() if line[:1] != "#"]
    install = next(line for line in lines if "apt-get install" in line).split()
    packages = {"bubblewrap", "libseccomp2", "tesseract-ocr"}
    packages |= {f"tesseract-ocr-{language}" for language in ("deu", "eng", "osd")}
    assert packages <= set(install)
    body = "\n".join(lines)
    assert "'profile bwrap /usr/bin/bwrap flags=(unconfined) {' '  userns,' '}'" in body
    assert "sysctl" not in body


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


def test_the_required_jobs_keep_their_names():
    """The ruleset on main requires scope, fast, core, isolation-preflight, docs, and secrets.

    A renamed job leaves its required check absent, so no pull request could merge. The secret
    scan reports under its display name, so that name is fixed too.
    """
    assert {"scope", "fast", "core", "isolation-preflight"} <= job_names(WORKFLOW)
    assert job_names(WORKFLOW.with_name("docs.yml")) == {"docs"}
    secrets = WORKFLOW.with_name("secrets.yml")
    assert job_names(secrets) == {"secrets"}
    assert "    name: Secret scan (gitleaks)" in secrets.read_text().splitlines()
    assert job_names(WORKFLOW) == {
        "scope",
        "fast",
        "core",
        "isolation-preflight",
        "isolation-container",
    }


# A draft pull request runs no job (CI is expensive); ready_for_review starts the run. A job
# skipped by its `if` reports success to a required check, so every job carries the condition,
# and the gated jobs keep it in front of the scope rule: a skipped scope must not start them.
NOT_A_DRAFT = "github.event_name != 'pull_request' || !github.event.pull_request.draft"


def test_every_workflow_skips_a_draft_pull_request_and_starts_on_ready_for_review():
    for path in sorted(WORKFLOW.parent.glob("*.yml")):
        if path.name == "agent-labels.yml":
            continue
        text = path.read_text()
        assert "types: [opened, synchronize, reopened, ready_for_review]" in text, path.name
        for name in job_names(path):
            lines = text.splitlines()
            start = lines.index(f"  {name}:")
            end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("  ") and not lines[i].startswith("   ")), len(lines))
            conditions = [line for line in lines[start:end] if line.startswith("    if:")]
            assert conditions and NOT_A_DRAFT in conditions[0], f"{path.name}:{name} runs on a draft"


@pytest.mark.parametrize("name", ["core", "isolation-preflight", "isolation-container"])
def test_a_failed_scope_job_still_runs_the_gated_jobs(name):
    """#11: a skipped job reports success, so only a successful scope may skip one."""
    body = job(name)
    assert [line.strip() for line in body if line.startswith("    needs:")] == ["needs: scope"]
    conditions = [line.strip() for line in body if line.startswith("    if:")]
    assert conditions == [
        f"if: ${{{{ ({NOT_A_DRAFT}) && !cancelled() && (needs.scope.result != 'success' "
        "|| needs.scope.outputs.code == 'true') }}"
    ]


def test_core_runs_strict_on_a_vm_of_its_own_without_a_queue():
    """The shared-host queue of #83 is gone: every hosted job gets a fresh VM."""
    body = job("core")
    assert "    concurrency:" not in body
    assert "      ICESHELF_CAPTURE_TEST_ISOLATION: strict" in body


# --- every job runs on a GitHub-hosted runner (ADR 0006, decision 4) -------------------------


def runners(workflow: Path) -> dict[str, list[str]]:
    """Each job's ``runs-on`` values, read as the workflow's two-space layout writes them."""
    found: dict[str, list[str]] = {}
    current = None
    for line in workflow.read_text().splitlines():
        if re.fullmatch(r"  [\w-]+:", line):
            current = line.strip().removesuffix(":")
        elif current and line.startswith("    runs-on:"):
            found.setdefault(current, []).append(line.split(":", 1)[1].strip())
    return found


def off_hosted(workflow: Path) -> list[str]:
    """Jobs not on exactly the hosted label, then every line that names a self-hosted pool."""
    found = runners(workflow)
    problems = [job for job in sorted(job_names(workflow)) if found.get(job) != [HOSTED]]
    lines = workflow.read_text().splitlines()
    return problems + [
        line.strip() for line in lines if "self-hosted" in line or "capture-ci" in line
    ]


def test_every_job_runs_on_a_github_hosted_runner():
    for workflow in (WORKFLOW, WORKFLOW.with_name("docs.yml"), WORKFLOW.with_name("secrets.yml")):
        assert off_hosted(workflow) == [], workflow.name


def test_a_self_hosted_label_is_found(tmp_path):
    """Negative case: the archive's pool label, put back on one job, is reported."""
    changed = WORKFLOW.read_text().replace(
        f"    runs-on: {HOSTED}", "    runs-on: [self-hosted, linux, x64, capture-ci]", 1
    )
    (tmp_path / "ci.yml").write_text(changed)
    assert off_hosted(tmp_path / "ci.yml") == [
        "scope",
        "runs-on: [self-hosted, linux, x64, capture-ci]",
    ]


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


DOCUMENTATION = (
    "docs/a.md",
    "docs/new/deep.md",
    "openwiki/p.md",
    "openwiki/new/deep.md",
    "AGENTS.md",
    "CLAUDE.md",
    "CONTRIBUTING.md",
    "SECURITY.md",
    ".github/ISSUE_TEMPLATE/01-bug.yml",
    ".github/pull_request_template.md",
)


@pytest.mark.parametrize(
    "names",
    [
        *((name,) for name in DOCUMENTATION),
        ("docs/a.md", "docs/new/deep.md"),
        ("docs/a.md", "openwiki/p.md"),
        DOCUMENTATION,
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
        ("GEMINI.md",),
        (".github/workflows/ci.yml",),
        ("scripts/check.sh",),
        ("unknown/new.bin",),
        ("docsx/lookalike.md",),
        ("openwikix/lookalike.md",),
        ("docs",),
        ("docs/a.md", "src/x.py"),
        ("README.md", "docs/a.md"),
        ("GEMINI.md", "docs/a.md"),
        ("openwiki/p.md", "src/x.py"),
        ("CONTRIBUTING.md", ".github/workflows/ci.yml"),
        (".github/dependabot.yml",),
        (".github/ISSUE_TEMPLATEx/a.yml",),
        ("pull_request_template.md",),
        ("src/AGENTS.md",),
        ("AGENTS.md.orig",),
        ("src/GEMINI.md",),
        ("SECURITY.mdx",),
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
        ("docs/a.md", "openwiki/a.md", "code=false"),
        ("README.md", "docs/README.md", "code=true"),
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


# --- the fast job gates every change and holds the documentation contract tests -------------

# #11: these files read docs/; core skips a documentation-only change, so fast must run them.
DOCUMENTATION_CONTRACT_TESTS = (
    "tests/test_consumer_contract.py",
    "tests/test_error_catalogue.py",
    "tests/test_license_inventory.py",
    "tests/test_readiness_contract.py",
)


def fast_selection() -> list[str]:
    found = steps("fast")
    listed = found[position(found, lambda step: "pytest" in (command(step) or ""))]
    return re.findall(r"tests/[\w/.-]+\.py(?:::\w+)?", command(listed) or "")


def test_the_fast_job_depends_on_no_other_job_and_keeps_its_own_group():
    body = job("fast")
    assert not any(line.startswith("    needs:") for line in body)
    assert [line.strip() for line in body if line.startswith("    if:")] == [f"if: {NOT_A_DRAFT}"]
    start = body.index("    concurrency:")
    group = body[start + 1].strip()
    assert group == "group: ci-fast-${{ github.event.pull_request.number || github.run_id }}"
    assert "ICESHELF_CAPTURE_TEST_ISOLATION" not in "\n".join(body)


def test_fast_holds_the_documentation_contract_tests():
    assert set(DOCUMENTATION_CONTRACT_TESTS) <= set(fast_selection())


def test_every_test_that_joins_a_documentation_path_is_listed():
    """A new test reading docs/ belongs in the list above, or a docs-only change can break it."""
    needle = "/ " + '"docs"'
    readers = {
        f"tests/{path.name}"
        for path in sorted((ROOT / "tests").glob("test_*.py"))
        if needle in path.read_text()
    }
    assert readers and readers <= set(DOCUMENTATION_CONTRACT_TESTS)


def test_every_fast_selection_names_an_existing_test():
    selection = fast_selection()
    assert "tests/test_ci_workflow.py" in selection and len(selection) >= 3
    for node in selection:
        path, _, name = node.partition("::")
        tree = ast.parse((ROOT / path).read_text())
        functions = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
        assert any(f.startswith("test_") for f in functions), path
        assert not name or name in functions, node


# --- actions are pinned and no job keeps the checkout token ---------------------------------

WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.yml"))
# Callers of the organization's reusable workflows: no steps, so no actions and no checkout.
ORG_CALLERS = {"agent-labels.yml"}
STEP_WORKFLOWS = [w for w in WORKFLOWS if w.name not in ORG_CALLERS]


def test_every_action_is_pinned_to_a_commit_with_its_version():
    """A tag can move; a full commit SHA cannot. Dependabot reads the version comment."""
    pinned = r"- uses: [\w.-]+/[\w.-]+@[0-9a-f]{40} # v\d+\.\d+\.\d+"
    assert len(STEP_WORKFLOWS) == 3
    for workflow in STEP_WORKFLOWS:
        used = [line.strip() for line in workflow.read_text().splitlines() if "uses:" in line]
        assert used, workflow.name
        for line in used:
            assert re.fullmatch(pinned, line), f"{workflow.name}: {line}"


def test_org_callers_pin_the_reusable_workflow_to_a_commit():
    """blackpenguin-labs/.github has no release tags, so the comment names the branch and date."""
    reusable = (
        r"uses: blackpenguin-labs/\.github/\.github/workflows/[\w.-]+\.yml"
        r"@[0-9a-f]{40} # main \d{4}-\d{2}-\d{2}"
    )
    assert {w.name for w in WORKFLOWS} - {w.name for w in STEP_WORKFLOWS} == ORG_CALLERS
    for workflow in WORKFLOWS:
        if workflow.name not in ORG_CALLERS:
            continue
        text = workflow.read_text()
        used = [line.strip() for line in text.splitlines() if "uses:" in line]
        assert len(used) == 1, f"{workflow.name}: {used}"
        assert re.fullmatch(reusable, used[0]), f"{workflow.name}: {used[0]}"
        assert "steps:" not in text, workflow.name


def test_no_job_keeps_the_checkout_credentials():
    for workflow in STEP_WORKFLOWS:
        lines = workflow.read_text().splitlines()
        checkouts = [i for i, line in enumerate(lines) if "uses: actions/checkout@" in line]
        assert checkouts, workflow.name
        for index in checkouts:
            options = [line.strip() for line in lines[index + 1 : index + 4]]
            assert options[0] == "with:", f"{workflow.name}:{index + 1}"
            assert "persist-credentials: false" in options, f"{workflow.name}:{index + 1}"
