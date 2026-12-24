"""The supported surface named in docs/consumer-contract.md exists and stays independent (#186)."""

import importlib
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.check_consumer_imports import CONTRACT, import_problems, imported, main, parse_surface

ROOT = Path(__file__).resolve().parents[1]

# Iceshelf runtime imports at dev@04a45d81 (2026-11-19), before migrating to inspect_features.
# The handover command scans the candidate host itself when either pin advances.
NG_IMPORTS = {
    "iceshelf_capture.batch_compose": {"create_batch_plan"},
    "iceshelf_capture.batch_execution": {"apply_batch_plan"},
    "iceshelf_capture.blank_pages": {"measure_ink"},
    "iceshelf_capture.core": {
        "CaptureError",
        "apply_plan",
        "batch_plan_from_inventories",
        "canonical_json",
        "check_plan",
        "inspect_pdf",
        "parse_layout",
        "parse_plan",
        "plan_from_inventory",
        "plan_source_hashes",
    },
    "iceshelf_capture.errors": {"CaptureError", "DeskewRejectedError", "IsolationError"},
    "iceshelf_capture.escl_protocol": {"ScanRegion"},
    "iceshelf_capture.escl_pull": {"escl_pull_report"},
    "iceshelf_capture.escl_queue_models": {"Device", "DeviceConfig"},
    "iceshelf_capture.feature_policy": {"check_features"},
    "iceshelf_capture.models": {"Inventory"},
    "iceshelf_capture.models_batch": {"Layout", "LayoutV2", "PlanV3", "PlanV4", "PlanV5"},
    "iceshelf_capture.models_blank": {"BlankPolicy"},
    "iceshelf_capture.models_boundary": {
        "Boundary",
        "BoundaryPolicy",
        "BoundarySetV2",
        "BoundaryV2",
        "Cue",
        "Producer",
    },
    "iceshelf_capture.models_escl": {"EsclReport"},
    "iceshelf_capture.models_features": {
        "FeatureReport",
        "FeatureReportV1",
        "FeatureReportV2",
        "FeatureReportV3",
    },
    "iceshelf_capture.models_intake": {
        "INTAKE_ID_PATTERN",
        "IntakeAck",
        "IntakeFile",
        "IntakeRecord",
    },
    "iceshelf_capture.models_proposal": {"Proposal"},
    "iceshelf_capture.models_recognition": {"RecognitionProfile", "profile_digest"},
    "iceshelf_capture.page_images": {"render_page_image"},
    "iceshelf_capture.pdf_io": {"_snapshot"},
    "iceshelf_capture.proposal_boundaries": {"digest", "validate_set"},
    "iceshelf_capture.proposals": {"propose"},
    "iceshelf_capture.recognition": {"recognize_pdf"},
    "iceshelf_capture.worker_runner": {"inventory_snapshot_result"},
}

# A host, web, database, model, or native PDF package in the importing process breaks ADR 0001.
FORBIDDEN = (
    "smartpaper",
    "smartpaper_ng",
    "app",
    "fastapi",
    "starlette",
    "asyncpg",
    "sqlalchemy",
    "corpus",
    "httpx",
    "requests",
    "numpy",
    "onnxruntime",
    "pikepdf",
    "pypdfium2",
    "PIL",
    "zxingcpp",
)


def documented() -> dict[str, set[str]]:
    return parse_surface(CONTRACT.read_text())


def test_the_contract_names_a_surface():
    surface = documented()
    assert len(surface) >= 20 and all(surface.values())
    assert "inspect_pdf" in surface["iceshelf_capture.core"]


@pytest.mark.parametrize(
    "row",
    [
        "| `iceshelf_capture.core` | `inspect_pdf`, ManifestV5 | names need backticks |",
        "| `iceshelf_capture.core` | `inspect_pdf` and `sha256` | only commas separate |",
        "| `iceshelf_capture.core` | | no names |",
        "| `iceshelf_capture.core` | `inspect_pdf`, `inspect_pdf` | a name twice |",
        "| iceshelf_capture.core | `inspect_pdf` | module needs backticks |",
        "| `iceshelf_capture.core` | `sha256` | x |\n" * 2,
    ],
)
def test_a_malformed_table_row_is_an_error_not_a_smaller_surface(row):
    with pytest.raises(ValueError, match="malformed import table row"):
        parse_surface(row)


def test_a_well_formed_row_is_parsed_completely():
    row = "| `iceshelf_capture.core` | `inspect_pdf`, `sha256` | use |"
    assert parse_surface(row) == {"iceshelf_capture.core": {"inspect_pdf", "sha256"}}


def test_the_output_check_vocabulary_is_part_of_the_supported_error_surface():
    """#207: hosts import the vocabulary to validate and log ``context["check"]``."""
    from iceshelf_capture.errors import OUTPUT_CHECKS

    assert {"OutputCheck", "OUTPUT_CHECKS"} <= documented()["iceshelf_capture.errors"]
    assert all(check.isascii() and check.islower() for check in OUTPUT_CHECKS)


def test_the_page_point_converters_are_part_of_the_supported_page_image_surface():
    """#53: without them every host repeats the rounding rules of the resized PNG."""
    converters = {"image_to_page_points", "normalized_to_page_points"}
    assert converters <= documented()["iceshelf_capture.page_images"]


def test_every_documented_name_can_be_imported():
    absent = [
        f"{module}.{name}"
        for module, names in documented().items()
        for name in sorted(names)
        if not hasattr(importlib.import_module(module), name)
    ]
    assert absent == []


def test_the_reference_consumer_uses_only_documented_names():
    used = imported(ROOT / "examples" / "neutral_consumer.py")
    assert used and import_problems(used, documented()) == {}


def test_the_host_on_the_a21_handover_path_has_two_imports_to_migrate():
    used = {(module, name) for module, names in NG_IMPORTS.items() for name in names}
    assert len(used) == 53
    unsupported = "outside the supported surface"
    assert import_problems(used, documented()) == {
        "iceshelf_capture.pdf_io._snapshot": unsupported,
        "iceshelf_capture.worker_runner.inventory_snapshot_result": unsupported,
    }


def test_handover_scans_the_supplied_host_and_checks_its_wheel(tmp_path, capsys):
    host = tmp_path / "adapter.py"
    host.write_text(
        "raise RuntimeError('the host must never be imported')\n"
        "from iceshelf_capture.pdf_io import _snapshot\n"
        "from iceshelf_capture.worker_runner import inventory_snapshot_result as inspect\n"
        "from iceshelf_capture.feature_policy import check_features\n"
    )
    assert main([str(tmp_path)]) == 1
    old = capsys.readouterr().out
    assert "Checked 3 distinct imports" in old
    assert "iceshelf_capture.pdf_io._snapshot: outside the supported surface" in old
    assert "worker_runner.inventory_snapshot_result: outside the supported surface" in old

    host.write_text(
        "from iceshelf_capture.core import inspect_features as inspect\n"
        "from iceshelf_capture.feature_policy import check_features\n"
        "import iceshelf_capture.models_features as models\n"
        "from iceshelf_capture import core\n"
        "from iceshelf_capture_unrelated import ignored\n"
    )
    assert main([str(host)]) == 0
    assert "Checked 4 distinct imports" in capsys.readouterr().out

    # A wheel predating a documented addition still fails the handover check.
    assert import_problems(
        {("iceshelf_capture.core", "absent_in_this_wheel")},
        {"iceshelf_capture.core": {"absent_in_this_wheel"}},
    ) == {"iceshelf_capture.core.absent_in_this_wheel": "unavailable in the installed package"}


def test_handover_detects_unsupported_modules_wildcards_and_an_empty_scan(tmp_path):
    host = tmp_path / "adapter.py"
    host.write_text(
        "import iceshelf_capture.worker_runner as worker\nfrom iceshelf_capture.core import *"
    )
    assert import_problems(imported(host), documented()) == {
        "iceshelf_capture.core.*": "outside the supported surface",
        "iceshelf_capture.worker_runner": "outside the supported surface",
    }
    host.write_text("import json\n")
    with pytest.raises(SystemExit) as empty:
        main([str(host)])
    assert empty.value.code != 0


def test_the_supported_modules_load_no_host_or_native_package():
    """A fresh interpreter, because this test process has already imported native readers."""
    modules = sorted(documented())
    script = (
        "import importlib, sys\n"
        f"for module in {modules!r}:\n"
        "    importlib.import_module(module)\n"
        f"print(sorted(set({FORBIDDEN!r}) & {{name.split('.')[0] for name in sys.modules}}))\n"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-c", script], capture_output=True, text=True, timeout=120
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "[]"
