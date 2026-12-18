# Iceshelf Capture

A local, deterministic PDF processing core with a command line (`iceshelf-capture`) for document
digitization. It inventories a PDF, records every change as an explicit, versioned plan, and
applies that plan to a new PDF. Originals are read only. A run counts as done only with its
`COMPLETE` receipt, which binds the outputs, the provenance manifest, and the plan.

The package is independent of any application. Iceshelf embeds it as a hash-pinned wheel
behind its scan lane, which ships disabled
([ADR 0003](docs/decisions/0003-smartpaper-ng-integration.md)), and another host uses the same
wheel through the [consumer contract](docs/consumer-contract.md). The repository has no
frontend, database, or service of its own. The software is in alpha.

## What it does

| Area | In short | Details |
| --- | --- | --- |
| Plan and apply | Rotation in 90-degree steps, page order, reasoned exclusion, split and merge across several inputs, lossless deskew of scans. Every page of every source is used or excluded with a reason | [One input](docs/cli.md#one-input-rotate-reorder-exclude), [Split and Merge](docs/cli.md#split-and-merge) |
| Verifiable runs | Provenance manifest, `COMPLETE` receipt, run journal, read-only status, and resume of an unchanged run | [Status and resume](docs/cli.md#status-and-resume), [recovery](docs/recovery.md) |
| Isolation | All native PDF work runs in sandboxed child processes (bubblewrap, seccomp, resource limits). Strict mode is the default and fails closed | [ADR 0002](docs/decisions/0002-native-work-isolation.md), [deployment isolation](docs/deployment-isolation.md) |
| PDF features | Per operation, outlines, links, layers, forms, signatures, and metadata are kept, removed with a record in `features.json`, or rejected. A composition reports lost catalog settings for each contributing source and output, including a warning when relative links lose their base URI | [PDF support matrix](docs/pdf-support.md) |
| Recognition | Barcodes and separator sheets, form zones, OCR, orientation, and skew as observations; proposals for splits and rotations; a searchable derivative. Recognition never changes a document | [Recognition, OCR, and geometry](docs/cli.md#recognition-ocr-and-geometry) |
| Intake | A spool with hash-addressed originals and acknowledged deliveries; scanner hand-over through a promoter or an eSCL pull | [Spool intake](docs/cli.md#spool-intake) |
| Embedding | Supported imports and commands, stable error codes (`error/1`), and a reference consumer | [Consumer contract](docs/consumer-contract.md) |

Not part of the package: a frontend, a database, the host's jobs and publication, calls to
model providers (boundary evidence produced by a model elsewhere is accepted as input under an
owner policy), MCP, crop, perspective correction, and dewarp. Capture writes normal PDF only;
a host that needs PDF/A converts and validates the output itself
([PDF/A](docs/pdf-support.md#pdfa)).

## Quickstart

Prerequisites: Linux, a supported Python (3.12 is the floor, see
[runtime compatibility](docs/compatibility.md)), and [uv](https://docs.astral.sh/uv/). The
default strict isolation needs bubblewrap, libseccomp, and permission to create unprivileged
user namespaces; `scripts/isolation-preflight.sh` checks a host. From the repository:

```bash
uv sync --locked
mkdir -p work
uv run python examples/make_sample.py work/sample.pdf
uv run iceshelf-capture inspect work/sample.pdf --json
uv run iceshelf-capture plan create work/sample.pdf --rotate 2:90 --output work/plan.json
uv run iceshelf-capture apply work/plan.json --input work/sample.pdf --output-dir work/result
uv run iceshelf-capture status work/result
```

The sample has three synthetic pages, and the plan turns page 2 a further 90 degrees clockwise.
`work/result` then holds `result.pdf`, `plan.json`, `features.json`, `manifest.json`, and
`COMPLETE`. Existing plan and result targets are never overwritten; use new names for another
run.

`inspect --json`, `plan create`, and `apply` print JSON on stdout; diagnostics go to stderr.
Exit code 0 is success, 1 a processing error, and 2 a usage error. `status` prints one line
and also exits with 3 for a resumable and 4 for a blocked run. Where the sandbox
prerequisites are missing, strict mode stops with `ISOLATION_UNAVAILABLE`. `--isolation limits-only` is for trusted local input
only, never for foreign uploads. Every command and its rules: [CLI guide](docs/cli.md).

## Embedding in an application

A host relies on the [consumer contract](docs/consumer-contract.md): the supported imports and
commands, the ownership split between Capture and the host, the outcomes of a run, and the
error codes. [examples/neutral_consumer.py](examples/neutral_consumer.py) is the reference for a
host that is not Iceshelf, and three example scripts
[check an installed wheel](docs/consumer-contract.md#checking-an-installed-wheel) outside the
source tree.

## Documentation

| Question | Document |
| --- | --- |
| Every command with its rules and limits | [CLI guide](docs/cli.md) |
| What a host application may rely on, and the error codes | [Consumer contract](docs/consumer-contract.md) |
| Supported Python, dependency, and isolation combinations | [Runtime compatibility](docs/compatibility.md) |
| What a crash leaves, restore from a backup, upgrade | [Recovery](docs/recovery.md) |
| Which PDF feature is kept, removed, or rejected | [PDF support matrix](docs/pdf-support.md) |
| Strict isolation in a container | [Deployment isolation](docs/deployment-isolation.md) |
| Contracts, boundaries, and their reasons | [Architecture](docs/architecture.md), [decisions](docs/decisions/) |
| Direction and priorities | [Roadmap](docs/roadmap.md) |
| Current work | The repository's open issues |
| Reporting a vulnerability | [Security policy](SECURITY.md) |
| Everything else, by question | [Documentation index](docs/README.md) |

## Development

[AGENTS.md](AGENTS.md) is the entry point for coding agents: it maps a kind of change to its
contract sources, its targeted tests, and its integration check.
[CONTRIBUTING](CONTRIBUTING.md) holds the rules for pull requests, validation, and
documentation. For a functional change:

```bash
uv sync --locked
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
ICESHELF_CAPTURE_TEST_ISOLATION=strict uv run --no-sync pytest
uv build
```

Tests use synthetic PDFs. Without `ICESHELF_CAPTURE_TEST_ISOLATION` the suite runs with `limits-only`
workers and skips what a host lacks; CI runs it through strict workers and fails instead. Test
prerequisites and the checks for workflows and documentation are in
[CONTRIBUTING](CONTRIBUTING.md#pull-requests-and-validation).

For OCR acceptance, run `ICESHELF_CAPTURE_REQUIRE_PREREQUISITES=1 uv run --no-sync pytest -m tessdata -rs`
and inspect the skip reasons. A skipped `tessdata` case is NOT_RUN, not evidence of acceptance.

## License

Apache License 2.0 ([LICENSE](LICENSE), [NOTICE](NOTICE),
[ADR 0006](docs/decisions/0006-public-release-as-iceshelf-capture.md)). Third-party dependencies keep
their own licenses; see the [license and dependency inventory](docs/native-licenses.md). The
package is not uploaded to any index yet. Private scans, secrets, and runtime artifacts stay
out of Git.
