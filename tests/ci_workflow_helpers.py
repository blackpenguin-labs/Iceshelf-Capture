"""Read .github/workflows as text for the CI workflow tests (ADR 0002, #98).

The dev environment carries no YAML parser, and the workflows keep a plain two-space layout.
A restructured file fails the tests that use these helpers instead of passing unseen.
"""

import re
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
STEP_KEY = r"^(?:      - |        ){}:"
# #26: the job-level condition that skips a draft pull request.
NOT_A_DRAFT = "github.event_name != 'pull_request' || !github.event.pull_request.draft"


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


def job_names(workflow: Path) -> set[str]:
    lines = workflow.read_text().splitlines()
    jobs = lines[lines.index("jobs:") + 1 :]
    return {line.strip().removesuffix(":") for line in jobs if re.fullmatch(r"  [\w-]+:", line)}
