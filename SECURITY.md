# Security policy

## Reporting a vulnerability

Report suspected vulnerabilities privately through GitHub's private vulnerability reporting:
open the repository's **Security** tab and choose **Report a vulnerability**. Do not open a
public issue, pull request, or discussion for a security problem.

Please include what is affected (version or commit), how to reproduce it with synthetic input,
and the impact you expect. Never attach real scans, personal data, or credentials; a minimal
synthetic PDF or a description of its structure is enough.

## What to expect

The maintainers acknowledge a report, assess it, and agree on a fix and a disclosure date with
the reporter through the private advisory. Fixed issues are published as GitHub security
advisories.

## Supported versions

The project is in alpha. Only the latest commit on `main` receives security fixes; there are no
maintained release branches yet.

## Scope

In scope: the `iceshelf-capture` Python package and CLI in this repository, including the worker
sandbox and its container profiles under `deploy/container/`. Out of scope: third-party
dependencies (report those upstream), and deployments or hosts that embed the package.
