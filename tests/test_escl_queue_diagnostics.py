"""Queue diagnostics: submitted keys and values never reach stderr or result files."""

import json

import pytest
from typer.testing import CliRunner

from iceshelf_capture.cli import app
from tests.escl_queue_helpers import Layout, submit, write_config
from tests.escl_sim import EsclSimulator, e1_one_sheet

MARKER = "SYNTHETIC-CONTENT-MARKER"
DEVICE = {
    "url": "https://127.0.0.1:9",
    "pin": "0" * 64,
    "allowed": {"duplex": False, "resolutions": [300], "colors": ["grayscale"]},
}


@pytest.fixture
def lay(tmp_path):
    return Layout(tmp_path)


def config(**changes):
    return {"schema_version": "escl-devices/1", "devices": {"a": DEVICE}, **changes}


def queue_args(lay):
    return [
        "escl-queue",
        str(lay.requests),
        str(lay.results),
        str(lay.spool),
        "--state",
        str(lay.state),
        "--device-config",
        str(lay.config),
        "--once",
        "--isolation",
        "limits-only",
    ]


@pytest.mark.parametrize(
    ("body", "shown"),
    [
        (config(**{MARKER: 1}), "<value>: extra_forbidden"),
        (config(devices={"a": {**DEVICE, MARKER: 1}}), "devices.<value>.<value>: extra_forbidden"),
        (config(devices={MARKER: DEVICE}), "devices.<value>"),
        # Names that are fields elsewhere must not survive as extra keys or dictionary keys.
        (config(pin=1), "<value>: extra_forbidden"),
        (config(devices={"url": 1}), "devices.<value>"),
        (config(devices={"a": {**DEVICE, "schema_version": 1}}), "devices.<value>.<value>"),
    ],
)
def test_cli_device_config_diagnostics_never_echo_keys(lay, body, shown):
    lay.config.write_text(json.dumps(body))
    result = CliRunner().invoke(app, queue_args(lay))
    assert result.exit_code == 1, result.output
    assert result.stdout == ""
    assert MARKER not in result.stderr
    assert shown in result.stderr
    for echoed in ("pin:", "url:", "devices.url", "devices.a", "schema_version:"):
        assert echoed not in result.stderr
    assert list(lay.results.iterdir()) == []
    assert list(lay.spool.iterdir()) == []


def test_cli_device_config_keeps_declared_field_locations(lay):
    lay.config.write_text(json.dumps(config(devices={"a": {**DEVICE, "url": 1}})))
    result = CliRunner().invoke(app, queue_args(lay))
    assert result.exit_code == 1
    assert "devices.<value>.url:" in result.stderr


def test_invalid_request_result_never_echoes_submitted_keys(lay, tls_material):
    with EsclSimulator(e1_one_sheet(), tls_material) as sim:
        write_config(lay.config, sim)
        request_id = submit(lay.requests, **{MARKER: 1})
        lay.run()
        assert not sim.requests
    result = lay.result(request_id)
    assert result["outcome"] == "request_invalid"
    assert MARKER not in json.dumps(result)
