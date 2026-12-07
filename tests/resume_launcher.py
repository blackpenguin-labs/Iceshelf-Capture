"""Test-only CLI launcher; never installed as an application entry point."""

from iceshelf_capture import resume
from iceshelf_capture.cli import app

resume._ALLOW_FAULT_POINTS = True
app()
