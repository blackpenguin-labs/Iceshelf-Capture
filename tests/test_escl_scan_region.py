"""#131: every eSCL job carries an explicit scan region, A4 unless configured otherwise."""

import itertools
import xml.etree.ElementTree as ET

import pytest

from iceshelf_capture.errors import CaptureError
from iceshelf_capture.escl_protocol import (
    A4_REGION,
    ESCL,
    PWG,
    SCAN,
    ScanRegion,
    parse_region,
    scan_settings,
)

UNITS = "escl:ThreeHundredthsOfInches"


def region_of(xml: bytes) -> tuple[ET.Element, dict[str, str]]:
    root = ET.fromstring(xml)
    regions = root.findall(f"{{{PWG}}}ScanRegions")
    assert len(regions) == 1, "exactly one pwg:ScanRegions"
    # A misplaced container in the scan namespace (the wording of the issue) is not eSCL.
    assert root.find(f"{{{SCAN}}}ScanRegions") is None
    members = regions[0].findall(f"{{{PWG}}}ScanRegion")
    assert len(members) == 1, "exactly one pwg:ScanRegion"
    values = {child.tag: (child.text or "") for child in members[0]}
    return root, values


def test_default_request_sends_a4_in_three_hundredths_of_an_inch():
    xml = scan_settings(False, 300, "grayscale")
    root, values = region_of(xml)
    assert root.tag == f"{{{SCAN}}}ScanSettings"
    assert values == {
        f"{{{PWG}}}ContentRegionUnits": UNITS,
        f"{{{PWG}}}XOffset": "0",
        f"{{{PWG}}}YOffset": "0",
        f"{{{PWG}}}Width": "2480",
        f"{{{PWG}}}Height": "3508",
    }


def test_units_value_is_a_resolvable_qname_in_the_escl_namespace():
    xml = scan_settings(False, 300, "grayscale")
    # The value is a namespaced keyword; its prefix must be declared on the document.
    text = xml.decode("utf-8")
    assert f'xmlns:escl="{ESCL}"' in text
    assert ESCL == SCAN
    prefix, local = UNITS.split(":")
    assert (prefix, local) == ("escl", "ThreeHundredthsOfInches")


@pytest.mark.parametrize(
    ("duplex", "resolution", "color"),
    list(itertools.product((False, True), (100, 200, 300, 600), ("grayscale", "rgb", "bw"))),
)
def test_every_supported_combination_carries_the_unscaled_region(duplex, resolution, color):
    region = ScanRegion(x_offset=12, y_offset=34, width=2550, height=4200)
    root, values = region_of(scan_settings(duplex, resolution, color, region=region))
    # The unit is fixed at 1/300 in; the requested resolution never scales the region.
    assert values[f"{{{PWG}}}Width"] == "2550"
    assert values[f"{{{PWG}}}Height"] == "4200"
    assert values[f"{{{PWG}}}XOffset"] == "12"
    assert values[f"{{{PWG}}}YOffset"] == "34"
    assert root.findtext(f"{{{SCAN}}}XResolution") == str(resolution)
    assert root.findtext(f"{{{SCAN}}}Duplex") == str(duplex).lower()
    assert root.findtext(f"{{{PWG}}}InputSource") == "Feeder"


def test_existing_settings_keep_their_namespaces_and_values():
    root = ET.fromstring(scan_settings(True, 600, "rgb"))
    assert root.findtext(f"{{{PWG}}}Version") == "2.0"
    assert root.findtext(f"{{{SCAN}}}ColorMode") == "RGB24"
    assert root.findtext(f"{{{PWG}}}DocumentFormat") == "application/pdf"
    assert root.findtext(f"{{{SCAN}}}DocumentFormatExt") == "application/pdf"


def test_a_longer_region_is_passed_through_without_an_a4_cap():
    long_sheet = ScanRegion(x_offset=0, y_offset=0, width=2480, height=7016)
    _, values = region_of(scan_settings(False, 300, "grayscale", region=long_sheet))
    assert values[f"{{{PWG}}}Height"] == "7016"


@pytest.mark.parametrize(
    "fields",
    [
        {"width": 0, "height": 3508},
        {"width": 2480, "height": 0},
        {"width": -1, "height": 3508},
        {"width": 2480, "height": 3508, "x_offset": -1},
        {"width": 2480, "height": 3508, "y_offset": -5},
        {"width": 3601, "height": 3508},
        {"width": 2480, "height": 36001},
        {"width": 3000, "height": 3508, "x_offset": 601},
        {"width": 2480, "height": 35000, "y_offset": 1001},
        {"width": True, "height": 3508},
        {"width": 2480.0, "height": 3508},
    ],
)
def test_invalid_regions_are_rejected(fields):
    with pytest.raises(CaptureError):
        ScanRegion(**fields)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("a4", A4_REGION),
        ("A4", A4_REGION),
        ("2480x7016", ScanRegion(width=2480, height=7016)),
        ("2400x3400+40+50", ScanRegion(x_offset=40, y_offset=50, width=2400, height=3400)),
    ],
)
def test_region_text_forms(text, expected):
    assert parse_region(text) == expected


@pytest.mark.parametrize(
    "text", ["", "letter", "2480", "2480x", "x3508", "2480x3508+1", "0x3508", "2480x3508+-1+0"]
)
def test_invalid_region_text_is_rejected(text):
    with pytest.raises(CaptureError):
        parse_region(text)
