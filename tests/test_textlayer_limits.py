"""Reader-aligned run-output and metadata limits."""

from types import SimpleNamespace

import pytest
from test_textlayer import layer_profile, layer_run  # noqa: F401

from iceshelf_capture import textlayer_execution, textlayer_planning
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.models_textlayer import TextLine
from iceshelf_capture.publication import canonical_json
from iceshelf_capture.status import MAX_JSON_BYTES
from iceshelf_capture.worker_protocol import EngineVersions

pytestmark = pytest.mark.tessdata


def test_run_outputs_use_composition_cap(request, tmp_path, monkeypatch):
    _, _, run, observation, plan, _, _ = request.getfixturevalue("layer_run")
    for module in (textlayer_planning, textlayer_execution):
        original = module.inventory_snapshot_result

        def checked(*args, _original=original, **kwargs):
            # Verify dispatch uses native_ops' 5000-page run-output limit, not
            # inventory's 1000-page input limit. No huge PDF is necessary.
            assert kwargs.get("operation") == "verify"
            return _original(*args, **kwargs)

        monkeypatch.setattr(module, "inventory_snapshot_result", checked)
    textlayer_execution.apply_textlayer_plan(plan, run, [observation], tmp_path / "layer")


def test_manifest_cannot_cross_reader_cap(request, tmp_path, monkeypatch):
    _, _, run, observation, plan, _, _ = request.getfixturevalue("layer_run")
    # Real 8 MiB canonical plan, built cheaply with synthetic repeated lines.
    # Only native/binding orchestration is stubbed; neither sizes nor cap are mocked.
    base = plan.outputs[0].pages[0]
    line = TextLine(text="A", polygon=base.lines[0].polygon)
    outputs = tuple(
        plan.outputs[0].model_copy(
            update={
                "source_file": f"result-{i}.pdf",
                "derivative_file": f"searchable-{i}.pdf",
                "pages": tuple(
                    base.model_copy(
                        update={
                            "page_number": j + 1,
                            "is_copy": j > 0,
                            "lines": (line,) * 16,
                            "line_count": 16,
                        }
                    )
                    for j in range(16)
                ),
            }
        )
        for i in range(1, 10)
    )
    large = plan.model_copy(update={"outputs": outputs})
    missing = MAX_JSON_BYTES - (len(canonical_json(large.model_dump(mode="json"))) + 1)
    extra, remainder = divmod(missing, 9 * 16 * 16)
    number = 0
    expanded = []
    for output in outputs:
        pages = []
        for page in output.pages:
            lines = []
            for _ in range(16):
                length = 1 + extra + (number < remainder)
                assert length <= 4096
                lines.append(line.model_copy(update={"text": "A" * length}))
                number += 1
            pages.append(page.model_copy(update={"lines": tuple(lines)}))
        expanded.append(output.model_copy(update={"pages": tuple(pages)}))
    large = large.model_copy(update={"outputs": tuple(expanded)})
    large = large.model_copy(update={"plan_digest": textlayer_planning.digest_plan(large)})
    assert len(canonical_json(large.model_dump(mode="json"))) + 1 == MAX_JSON_BYTES
    monkeypatch.setattr(textlayer_execution, "create_textlayer_plan", lambda *a, **k: large)
    monkeypatch.setattr(
        textlayer_execution, "source_run", lambda *a: (None, None, None, [b"pdf"] * 9)
    )
    monkeypatch.setattr(
        textlayer_execution,
        "inventory_snapshot_result",
        lambda *a, **k: SimpleNamespace(
            engine_versions=EngineVersions(pikepdf="test", qpdf="test")
        ),
    )

    def native(request, **kwargs):
        if request.operation == "textlayer_transform":
            from pathlib import Path

            Path(request.output_path).write_bytes(b"synthetic derivative")

    monkeypatch.setattr(textlayer_execution, "run_worker", native)
    target = tmp_path / "too-large"
    with pytest.raises(CaptureError, match="JSON reader byte limit"):
        textlayer_execution.apply_textlayer_plan(large, run, [observation], target)
    assert not (target / "COMPLETE").exists()
