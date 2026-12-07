# ADR 0001: Standalone core, integrated target runtime

Status: accepted as a development direction, 2026-10-20.

SmartPaper needs the same PDF processing from CLI, REST, and eventually MCP. A
separate, reusable core eases testing, evaluation runs, and versioning.
An additional complete application would duplicate authentication, queue, and data storage.

We build a standalone Python package with a CLI in its own repository.
Import: `smartpaper_capture`, CLI: `spdf`, Python >=3.12, uv, src layout, Pydantic/Typer.
pikepdf is the first write engine; PDFium is an independent test reader. SmartPaper later
embeds a pinned wheel. Adapters, migrations, permissions, and REST/MCP belong to the
integration; native processing runs in its own scan worker, model inference separately.

The repository is private at first. No product license is chosen without a decision by the
owner. No frontend and no second database or auth management will be created.
Go/Rust are added only when a need is demonstrated. Providers are optional expansion stages;
the first baseline needs no cloud, GPU, or model API.

Consequence: early CLI results are usable independently of SmartPaper. A standalone
service remains possible later but is not a delivery goal now. The first slice is local;
tenant isolation and production sandboxing are accepted only with the integration path.

The earlier concept working title `smartpaper-scan-core` is replaced. The name
`smartpaper-captuee` mentioned in a message was not an existing target; the existing repository
was found as `smartpaper-capture`. No repository was renamed.
