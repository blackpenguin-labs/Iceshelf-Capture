"""#26: a draft pull request runs no CI job, except the secret scan; Dependabot is monthly.

A job skipped by its `if` reports success to a required check, so every job of ci.yml and
docs.yml except `core` carries the draft condition, and the gated jobs keep it in front of the
scope rule: a skipped scope must not start them. `core` runs on a draft and fails, so the required
check stays red until the ready_for_review run on the same head reports its own result. The
secret scan stays on drafts, because a secret pushed to a draft of this public repository is
public too.
"""

import re
from pathlib import Path

import pytest

from tests.ci_workflow_helpers import NOT_A_DRAFT, ROOT, WORKFLOW

PR_TYPES = "    types: [opened, synchronize, reopened, ready_for_review]"


def first_conditions(workflow: Path) -> dict[str, str]:
    """The first job-level ``if:`` of each job, or an empty string."""
    found: dict[str, str] = {}
    current = None
    lines = workflow.read_text().splitlines()
    for line in lines[lines.index("jobs:") + 1 :]:
        if re.fullmatch(r"  [\w-]+:", line):
            current = line.strip().removesuffix(":")
            found[current] = ""
        elif current and line.startswith("    if:") and not found[current]:
            found[current] = line.strip()
    return found


@pytest.mark.parametrize("name", ["ci.yml", "docs.yml"])
def test_a_draft_pull_request_runs_no_job_and_ready_for_review_starts_one(name):
    workflow = WORKFLOW.with_name(name)
    assert PR_TYPES in workflow.read_text().splitlines()
    conditions = first_conditions(workflow)
    # core is the exception: it runs on a draft and fails there (tests/test_ci_core_shards.py).
    conditions.pop("core", None)
    assert conditions and all(NOT_A_DRAFT in value for value in conditions.values()), conditions


def trigger_block(workflow: Path) -> list[str]:
    """The lines of the top-level ``on:`` mapping, up to the next top-level key."""
    lines = workflow.read_text().splitlines()
    start = lines.index("on:") + 1
    end = next(i for i in range(start, len(lines)) if re.match(r"\S", lines[i]))
    return [line for line in lines[start:end] if line.strip() and not line.lstrip().startswith("#")]


def test_the_secret_scan_still_runs_on_a_draft_pull_request():
    secrets = WORKFLOW.with_name("secrets.yml")
    assert first_conditions(secrets) == {"secrets": ""}
    # The whole trigger mapping is pinned: pull_request without any filter runs on opened,
    # synchronize, and reopened, so no push to a draft or a ready pull request goes unscanned.
    assert trigger_block(secrets) == [
        "  push:",
        "    branches: [main]",
        "  pull_request:",
        "  workflow_dispatch:",
    ]


def test_dependabot_opens_its_grouped_pull_requests_monthly():
    text = (ROOT / ".github" / "dependabot.yml").read_text()
    assert text.count('interval: "monthly"') == 2
    assert "weekly" not in text and text.count("    groups:") == 2
