"""#26: a draft pull request runs no CI job, except the secret scan; Dependabot is monthly.

A job skipped by its `if` reports success to a required check, so every job of ci.yml and
docs.yml carries the draft condition, and the gated jobs keep it in front of the scope rule: a
skipped scope must not start them. ready_for_review starts the full run on the same head. The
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
    assert conditions and all(NOT_A_DRAFT in value for value in conditions.values()), conditions


def test_the_secret_scan_still_runs_on_a_draft_pull_request():
    secrets = WORKFLOW.with_name("secrets.yml")
    assert first_conditions(secrets) == {"secrets": ""}
    lines = secrets.read_text().splitlines()
    after = lines[lines.index("  pull_request:") + 1]
    # Without `types`, pull_request runs on opened, synchronize, and reopened; a `types` list
    # must keep all three, so no push to a draft or a ready pull request goes unscanned.
    if after.startswith("    types:"):
        listed = {item.strip() for item in after.split("[", 1)[1].rstrip("]").split(",")}
        assert {"opened", "synchronize", "reopened"} <= listed, after


def test_dependabot_opens_its_grouped_pull_requests_monthly():
    text = (ROOT / ".github" / "dependabot.yml").read_text()
    assert text.count('interval: "monthly"') == 2
    assert "weekly" not in text and text.count("    groups:") == 2
