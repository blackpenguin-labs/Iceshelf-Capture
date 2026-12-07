"""#131 against a synthetic device that, like the Dev device, scans 8.5 x 15.5 in by default."""

import io
import json
import math

import pikepdf
import pytest
from typer.testing import CliRunner

from iceshelf_capture.cli import app
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.escl_protocol import ScanRegion
from iceshelf_capture.escl_pull import escl_pull
from tests.escl_queue_helpers import Layout, submit, write_config
from tests.escl_sim import EsclSimulator, Scenario, SheetResponse, TimelineStep, sheet_pdf
from tests.escl_sim_types import ScanSettings

SQRT2 = math.sqrt(2)


def sheet_scenario(pages: int = 1) -> Scenario:
    return Scenario(
        timeline=[
            TimelineStep("Processing", pages, "ScannerAdfProcessing", at_seconds=0.0),
            TimelineStep(
                "Completed", pages, "ScannerAdfEmpty", pwg_state="Idle", after_documents=1
            ),
        ],
        next_documents=[SheetResponse(pages=pages)],
    )


def geometry(data: bytes) -> list[tuple[float, float, int, int]]:
    """Per page: MediaBox width and height in points, embedded image width and height."""
    pages = []
    with pikepdf.open(io.BytesIO(data)) as pdf:
        for page in pdf.pages:
            box = [float(value) for value in page.MediaBox]
            (image,) = page.get_images().values()
            pages.append((box[2] - box[0], box[3] - box[1], int(image.Width), int(image.Height)))
    return pages


def assert_a4(data: bytes) -> None:
    for width_pt, height_pt, width_px, height_px in geometry(data):
        assert abs(height_pt / width_pt / SQRT2 - 1) <= 0.02, (width_pt, height_pt)
        assert abs(height_px / width_px / SQRT2 - 1) <= 0.02, (width_px, height_px)


@pytest.fixture
def roots(tmp_path):
    spool, state = tmp_path / "spool", tmp_path / "state"
    spool.mkdir()
    state.mkdir(mode=0o700)
    return spool, state


def pull(sim, roots, **kwargs):
    return escl_pull(
        sim.url, *roots, pin=sim.tls.fingerprint_sha256, mode="limits-only",
        poll_interval=0.005, **kwargs,
    )  # fmt: skip


def promoted_pdf(spool, report) -> bytes:
    assert report.outcome == "promoted", report
    return (spool / report.receipt.location / report.receipt.staging_name).read_bytes()


def test_simulator_without_region_returns_the_maximum_feeder_length():
    # Reproduces Iceshelf #927: 612 x 1116 pt, 2550 x 4650 px at 300 dpi.
    assert geometry(sheet_pdf(ScanSettings(x_resolution=300))) == [(612.0, 1116.0, 2550, 4650)]


def test_default_pull_requests_a4_and_yields_a4_geometry(roots, tls_material):
    with EsclSimulator(sheet_scenario(), tls_material) as sim:
        report = pull(sim, roots)
        assert sim.scan_settings.region == (2480, 3508, 0, 0)
    data = promoted_pdf(roots[0], report)
    assert_a4(data)
    (page,) = geometry(data)
    assert page[2:] == (2480, 3508)


def test_duplex_at_600_dpi_keeps_the_region_in_three_hundredths(roots, tls_material):
    with EsclSimulator(sheet_scenario(pages=2), tls_material) as sim:
        report = pull(sim, roots, duplex=True, resolution=600, color="rgb")
        assert sim.scan_settings.region == (2480, 3508, 0, 0)
        assert sim.scan_settings.x_resolution == 600
    data = promoted_pdf(roots[0], report)
    assert_a4(data)
    assert [page[2:] for page in geometry(data)] == [(4960, 7016)] * 2


def test_explicit_longer_region_is_not_cut_to_a4(roots, tls_material):
    long_sheet = ScanRegion(width=2480, height=7016)
    with EsclSimulator(sheet_scenario(), tls_material) as sim:
        report = pull(sim, roots, region=long_sheet)
        assert sim.scan_settings.region == (2480, 7016, 0, 0)
    ((width_pt, height_pt, width_px, height_px),) = geometry(promoted_pdf(roots[0], report))
    assert (width_px, height_px) == (2480, 7016)
    assert height_pt == pytest.approx(7016 * 72 / 300)


def test_invalid_region_never_contacts_the_device(roots, tls_material):
    with EsclSimulator(sheet_scenario(), tls_material) as sim:
        with pytest.raises(CaptureError):
            pull(sim, roots, region=object())
        assert sim.requests == []


@pytest.mark.parametrize("region", ["0x3508", "2480x36001", "letter", "2480x3508+-1+0"])
def test_cli_invalid_region_is_a_configuration_failure_without_a_job(roots, tls_material, region):
    with EsclSimulator(sheet_scenario(), tls_material) as sim:
        result = CliRunner().invoke(
            app,
            [
                "escl-pull", sim.url, str(roots[0]), "--state", str(roots[1]),
                "--pin", sim.tls.fingerprint_sha256, "--region", region,
                "--isolation", "limits-only",
            ],
        )  # fmt: skip
        assert result.exit_code == 4, result.output
        assert json.loads(result.stdout)["reason"] == "configuration_error"
        assert sim.requests == []


def test_cli_region_option_reaches_the_device(roots, tls_material):
    with EsclSimulator(sheet_scenario(), tls_material) as sim:
        result = CliRunner().invoke(
            app,
            [
                "escl-pull", sim.url, str(roots[0]), "--state", str(roots[1]),
                "--pin", sim.tls.fingerprint_sha256, "--region", "2400x3400+40+50",
                "--isolation", "limits-only", "--poll-interval", "0.005",
            ],
        )  # fmt: skip
        assert result.exit_code == 0, result.output
        assert sim.scan_settings.region == (2400, 3400, 40, 50)


# -- escl-queue: requests from Iceshelf stay escl-request/1 -----------------------------


_ABSENT = object()


def config_with(lay, sim, version, region=_ABSENT):
    write_config(lay.config, sim)
    data = json.loads(lay.config.read_text())
    data["schema_version"] = version
    if region is not _ABSENT:
        data["devices"]["office"]["region"] = region
    lay.config.write_text(json.dumps(data))


@pytest.mark.parametrize("version", ["escl-devices/1", "escl-devices/2"])
def test_queue_request_without_region_scans_a4(tmp_path, tls_material, version):
    lay = Layout(tmp_path)
    with EsclSimulator(sheet_scenario(), tls_material) as sim:
        config_with(lay, sim, version)
        request_id = submit(lay.requests)  # an unchanged escl-request/1 body
        lay.run()
        assert sim.scan_settings.region == (2480, 3508, 0, 0)
    assert lay.result(request_id)["outcome"] == "promoted"
    (batch,) = lay.batches()
    (document,) = [path for path in batch.iterdir() if path.suffix == ".pdf"]
    assert_a4(document.read_bytes())


def test_queue_device_region_lets_longer_sheets_through(tmp_path, tls_material):
    lay = Layout(tmp_path)
    with EsclSimulator(sheet_scenario(), tls_material) as sim:
        config_with(lay, sim, "escl-devices/2", {"width": 2480, "height": 7016})
        request_id = submit(lay.requests)
        lay.run()
        assert sim.scan_settings.region == (2480, 7016, 0, 0)
    assert lay.result(request_id)["outcome"] == "promoted"


@pytest.mark.parametrize(
    ("version", "region"),
    [
        ("escl-devices/1", {"width": 2480, "height": 7016}),  # a region needs /2
        ("escl-devices/1", None),  # even an explicit null region field needs /2
        ("escl-devices/2", {"width": 0, "height": 3508}),
        ("escl-devices/2", {"width": 2480, "height": 3508, "y_offset": -1}),
        ("escl-devices/2", {"width": 2480, "height": 36001}),
        ("escl-devices/2", {"width": 2480, "height": 3508, "unit": "mm"}),
        ("escl-devices/2", {"width": "2480", "height": 3508}),
    ],
)
def test_invalid_device_region_stops_the_queue_before_any_job(
    tmp_path, tls_material, version, region
):
    lay = Layout(tmp_path)
    with EsclSimulator(sheet_scenario(), tls_material) as sim:
        config_with(lay, sim, version, region)
        request_id = submit(lay.requests)
        with pytest.raises(CaptureError, match="Invalid device config"):
            lay.run()
        assert sim.requests == []
    assert (lay.requests / f"{request_id}.json").exists()
    assert not (lay.results / f"{request_id}.json").exists()
