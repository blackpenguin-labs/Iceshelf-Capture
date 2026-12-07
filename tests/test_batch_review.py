"""Regression evidence for the bounded batch review findings (issue #6)."""

import hashlib
import io
import json
from dataclasses import replace
from pathlib import Path

import pikepdf
import pytest
from batch_helpers import make_input, make_plan
from test_batch_compose import layout_for
from test_batch_planning import inventory, plan
from typer.testing import CliRunner

from iceshelf_capture import batch_compose, batch_execution, batch_planning, limits
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.cli import app
from iceshelf_capture.errors import CaptureError, IsolationError
from iceshelf_capture.models_batch import ExcludeInstance
from iceshelf_capture.models_features import CatalogEntries, DocumentFeaturesV4
from iceshelf_capture.publication import canonical_json, sha256
from iceshelf_capture.worker_protocol import InventoryResult, WorkerRequest
from iceshelf_capture.worker_runner import inventory_snapshot_result


def test_copy_growth_hits_file_limit(tmp_path, monkeypatch):
    source = make_input(tmp_path / "source.pdf", "A", count=1)
    # Repeated page dictionaries grow even though the content stream can be shared.
    draft = make_plan([source], [[(1, 1, 0, n > 0) for n in range(200)]])
    cap = source.stat().st_size * 2
    monkeypatch.setattr(
        limits, "DEFAULT_LIMITS", replace(limits.DEFAULT_LIMITS, file_size_bytes=cap)
    )
    out = tmp_path / "out"
    with pytest.raises(IsolationError, match="RESOURCE_LIMIT|OUTPUT_INVALID"):
        apply_batch_plan(draft, [source], out)
    assert not (out / "COMPLETE").exists()


def test_oversized_transform_request_precedes_mkdir(tmp_path, monkeypatch):
    source = make_input(tmp_path / "source.pdf", "A")
    draft = make_plan([source], [[(1, 1, 0, False)]], ((1, 2, "omit"),))
    # Inventory requests still fit; the complete transform request does not.
    monkeypatch.setattr(
        limits, "DEFAULT_LIMITS", replace(limits.DEFAULT_LIMITS, request_bytes=2048)
    )
    out = tmp_path / "out"
    with pytest.raises(
        CaptureError, match="Transform request exceeds the worker request byte limit"
    ):
        apply_batch_plan(draft, [source], out)
    assert not out.exists()


def large_request(reason):
    inventories = tuple(inventory(str(k), 1000) for k in range(5))
    # 5,000 source pages, 4,999 exclusions and 5,000 output occurrences (copies).
    draft = plan(
        [[("input-1:page:1", n > 0, 0) for n in range(5000)]],
        inventories=inventories,
    )
    exclusions = tuple(
        ExcludeInstance(source_page_id=f"input-{k}:page:{p}", reason=reason)
        for k in range(1, 6)
        for p in range(1, 1001)
        if (k, p) != (1, 1)
    )
    draft = draft.model_copy(update={"exclusions": exclusions})
    draft = draft.model_copy(update={"plan_digest": batch_planning.digest_batch_plan(draft)})
    batch_planning.validate_batch_plan(draft, inventories)
    return WorkerRequest(
        operation="transform_batch",
        input_path="/job/input-1.pdf",
        input_paths=tuple(f"/job/input-{k}.pdf" for k in range(1, 6)),
        output_paths=("/job/output-1.pdf",),
        batch_plan=draft,
        expected_inventories=inventories,
    )


def test_large_ascii_request_fits_8_mib():
    request = large_request("x" * 500)
    # Include even a 5,000th reason in the measured upper bound.
    size = len(request.model_dump_json().encode()) + 600
    assert 4 * limits.MiB < size < limits.DEFAULT_LIMITS.request_bytes == 8 * limits.MiB


def test_unicode_reason_worst_case_exceeds_cap():
    # 500 Unicode characters can occupy 2,000 UTF-8 bytes; 8 MiB cannot
    # accommodate every legal reason. Such requests must fail preflight, not in a worker.
    assert len(large_request("\U0001f600" * 500).model_dump_json().encode()) > 8 * limits.MiB


def test_unicode_oversize_is_rejected_before_mkdir(tmp_path, monkeypatch):
    request = large_request("\U0001f600" * 500)
    inventories = iter(request.expected_inventories)
    monkeypatch.setattr(batch_execution, "_snapshot", lambda path: b"synthetic snapshot")

    def inventoried(data, **kwargs):
        item = next(inventories)
        return InventoryResult(
            inventory=item,
            annotation_references=((),) * len(item.pages),
            page_digests=("0" * 64,) * len(item.pages),
            features=DocumentFeaturesV4(
                source=item.source, catalog=CatalogEntries(kinds=(), unknown_entries=0)
            ),
        )

    monkeypatch.setattr(batch_execution, "inventory_snapshot_result", inventoried)
    out = tmp_path / "out"
    with pytest.raises(
        CaptureError, match="Transform request exceeds the worker request byte limit"
    ):
        apply_batch_plan(request.batch_plan, [tmp_path / str(k) for k in range(5)], out)
    assert not out.exists()


def test_cli_plan_read_is_bounded(tmp_path, monkeypatch):
    source = make_input(tmp_path / "source.pdf", "A")
    path = tmp_path / "plan.json"
    path.write_bytes(b" " * (8 * limits.MiB + 1))
    # Prohibit the old unbounded API, independently of the parse failure.
    monkeypatch.setattr(type(path), "read_bytes", lambda self: pytest.fail("unbounded plan read"))
    out = tmp_path / "out"
    result = CliRunner().invoke(
        app, ["apply", str(path), "--input", str(source), "--output-dir", str(out)]
    )
    assert result.exit_code == 1
    assert "Plan exceeds 8388608 bytes" in result.stderr
    assert not out.exists()


def test_same_rotation_content_substitution_is_rejected(tmp_path, monkeypatch):
    source = make_input(tmp_path / "source.pdf", "A")
    draft = make_plan([source], [[(1, 1, 0, False), (1, 2, 0, False)]])
    original = batch_execution.run_worker
    calls = []

    def substitute(request, **kwargs):
        calls.append(request.operation)
        response = original(request, **kwargs)
        if request.operation == "transform_batch":
            path = request.output_paths[0]
            with pikepdf.open(path) as pdf:
                with pikepdf.Pdf.new() as wrong:
                    wrong.pages.append(pdf.pages[0])
                    wrong.pages.append(pdf.pages[0])
                    data = io.BytesIO()
                    wrong.save(data)
            Path(path).write_bytes(data.getvalue())
        return response

    monkeypatch.setattr(batch_execution, "run_worker", substitute)
    out = tmp_path / "out"
    with pytest.raises(IsolationError, match="OUTPUT_INVALID"):
        apply_batch_plan(draft, [source], out)
    assert calls == ["transform_batch", "verify_batch"]
    assert not (out / "COMPLETE").exists()
    assert not (out / "result-1.pdf").exists()


def test_digest_decodes_arrays_in_order_and_includes_mediabox(tmp_path):
    source = tmp_path / "source.pdf"
    contents = [b"q 1 0 0 1 10 20 cm ", b"Q"]
    with pikepdf.Pdf.new() as pdf:
        page = pdf.add_blank_page(page_size=(300, 400))
        page.obj.Contents = pikepdf.Array([pdf.make_stream(part) for part in contents])
        pdf.save(source, compress_streams=True)
    result = inventory_snapshot_result(source.read_bytes(), mode=limits.DEFAULT_MODE)
    expected = hashlib.sha256(b"".join(contents) + canonical_json([0.0, 0.0, 300.0, 400.0]))
    assert result.page_digests == (expected.hexdigest(),)
    assert "page_digests" not in result.inventory.model_dump()
    with pikepdf.open(source) as pdf:
        pdf.pages[0].obj.MediaBox = [0, 0, 301, 400]
        with io.BytesIO() as stream:
            pdf.save(stream)
            changed = inventory_snapshot_result(stream.getvalue(), mode=limits.DEFAULT_MODE)
    assert changed.page_digests != result.page_digests


@pytest.mark.parametrize("phase", ["transform_batch", "verify_batch"])
def test_mid_apply_deadline(tmp_path, monkeypatch, phase):
    source = make_input(tmp_path / "source.pdf", "A")
    draft = make_plan([source], [[(1, 1, 0, False), (1, 2, 0, False)]])
    original = batch_execution.run_worker
    # Allow normal preflight/transform startup under suite load before injecting the
    # sleeping child at the selected phase; this is not a one-second performance test.
    monkeypatch.setattr(
        limits, "DEFAULT_LIMITS", replace(limits.DEFAULT_LIMITS, wall_seconds_per_apply=5)
    )
    calls = []

    def expire(request, **kwargs):
        calls.append(request.operation)
        if request.operation == phase:
            request = request.model_copy(update={"test_operation": "sleep"})
            return original(request, allow_test_operations=True, **kwargs)
        return original(request, **kwargs)

    monkeypatch.setattr(batch_execution, "run_worker", expire)
    out = tmp_path / "out"
    # Strict mode clears the child test-hook environment flag by design.
    with pytest.raises(IsolationError, match="WORKER_TIMEOUT"):
        apply_batch_plan(draft, [source], out, isolation="limits-only")
    assert phase in calls
    assert out.is_dir()
    assert not (out / "COMPLETE").exists()


@pytest.mark.parametrize("entry", ["compose", "apply"])
@pytest.mark.parametrize("limit", ["bytes", "pages"])
def test_inventory_stops_at_running_limit(tmp_path, monkeypatch, entry, limit):
    paths = [make_input(tmp_path / f"{k}.pdf", str(k)) for k in range(3)]
    draft = make_plan(paths, [[(k, p, 0, False) for k in range(1, 4) for p in (1, 2)]])
    module = batch_compose if entry == "compose" else batch_execution
    calls = []
    original = module.inventory_snapshot_result

    def track(data, **kwargs):
        calls.append(sha256(data))
        return original(data, **kwargs)

    monkeypatch.setattr(module, "inventory_snapshot_result", track)
    if limit == "bytes":
        monkeypatch.setattr(module, "MAX_TOTAL_INPUT_BYTES", paths[0].stat().st_size)
        message, expected_calls = "Batch inputs exceed 268435456 bytes", 1
    else:
        monkeypatch.setattr(batch_planning, "MAX_PLAN_PAGES", 3)
        message, expected_calls = "Batch inputs exceed 3 pages in total", 2
    out = tmp_path / "out"
    with pytest.raises(CaptureError, match=message):
        if entry == "compose":
            batch_compose.create_batch_plan(paths, layout_for([["1:1"]]))
        else:
            apply_batch_plan(draft, paths, out)
    assert len(calls) == expected_calls
    assert not out.exists()


@pytest.mark.parametrize("field", ["pages", "exclusions"])
@pytest.mark.parametrize(
    "reference", ["9" * 10000 + ":1", "1:" + "9" * 10000], ids=["input-width", "page-width"]
)
def test_huge_layout_digits_are_not_echoed(tmp_path, field, reference):
    source = make_input(tmp_path / "source.pdf", "A")
    data = {"schema_version": "layout/1", "outputs": [{"pages": ["1:1"]}]}
    if field == "pages":
        data["outputs"][0]["pages"] = [reference]
    else:
        data["exclusions"] = [{"page": reference, "reason": "omit"}]
    layout = tmp_path / "layout.json"
    layout.write_text(json.dumps(data))
    result = CliRunner().invoke(
        app,
        [
            "plan",
            "compose",
            "--input",
            str(source),
            "--layout",
            str(layout),
            "--output",
            str(tmp_path / "plan.json"),
        ],
    )
    assert result.exit_code == 1
    assert result.stderr.endswith("Error: Invalid layout file (schema layout/1 or layout/2).\n")
    assert len(result.stderr) < 150
    assert "99999" not in result.stderr
