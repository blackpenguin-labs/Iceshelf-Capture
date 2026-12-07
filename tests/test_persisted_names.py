"""Persisted names keep their old literal after the rename to iceshelf-capture (ADR 0006).

Run directories, intake stores, spools, and output PDFs written by earlier wheels carry these
names, and this package and the Iceshelf adapter read them back. Changing one is a format change
that needs its own owner decision, not part of the mechanical rename. The spool, promotion, mail,
and `.spdf-` temporary names are also exercised by the ingest, promote, mail-store, and recovery
tests that create and recover them.
"""

import json

import pikepdf

from iceshelf_capture import __version__, intake_move, intake_store, journal, mail_store
from iceshelf_capture.core import apply_plan, create_plan
from iceshelf_capture.escl_queue_models import make_result
from iceshelf_capture.models_intake import IntakeRecord
from iceshelf_capture.native_textlayer import make_font
from iceshelf_capture.textlayer_stream import FONT_NAME


def test_a_run_keeps_its_old_control_directory(source, tmp_path):
    output = tmp_path / "run"
    apply_plan(create_plan(source, ((1, 90),)), source, output)
    assert journal.CONTROL_DIR == ".spcap"
    assert (output / ".spcap" / "journal.jsonl").is_file()
    assert not [path.name for path in output.rglob("*") if "iceshelf" in path.name]
    started = json.loads((output / ".spcap" / "journal.jsonl").read_text().splitlines()[0])
    assert started["event"] == "started"
    assert started["engine_versions"]["smartpaper_capture"] == __version__
    manifest = json.loads((output / "manifest.json").read_text())
    assert manifest["engine_versions"]["smartpaper_capture"] == __version__


def test_spool_and_staging_names_keep_their_old_literal():
    assert intake_move.HIDDEN_PREFIX == ".spcap-moving-"
    assert intake_store.SPOOL_LOCK_NAME == ".spcap-ingest.lock"
    assert mail_store.TEMPORARY_PREFIX == ".spcap-mail-"
    assert mail_store.PUBLISH_PREFIX == ".spdf-"


def test_records_keep_the_old_version_key():
    assert "smartpaper_capture" in IntakeRecord.model_fields
    result = make_result("request-1", None, "no_document")
    assert result.model_dump()["smartpaper_capture"] == __version__


def test_text_layer_font_resources_keep_their_old_names():
    assert FONT_NAME == "/SPCAPText"
    with pikepdf.Pdf.new() as pdf:
        font = make_font(pdf, {"a": 1}, b"\0")
        assert font.BaseFont == "/SPCAPGlyphless"
        assert font.DescendantFonts[0].FontDescriptor.FontName == "/SPCAPGlyphless"
        assert b"/CMapName /SPCAPUnicode def" in font.ToUnicode.read_bytes()
