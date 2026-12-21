"""Structured deskew rejection: every rejected page is listed with index and reason (#71)."""

import json
import pickle

import pytest
from deskew_fixtures import center_block, corner_note, image_page
from test_deskew_apply import sheet
from typer.testing import CliRunner

from corpus.scansim import Distortion, simulate
from iceshelf_capture import batch_compose
from iceshelf_capture.batch_compose import create_batch_plan
from iceshelf_capture.cli import app
from iceshelf_capture.errors import (
    CaptureError,
    DeskewRejectedError,
    IsolationError,
    RejectedDeskew,
)
from iceshelf_capture.models_batch import LayoutOutputV2, LayoutV2


@pytest.fixture(scope="module")
def inputs(tmp_path_factory):
    root = tmp_path_factory.mktemp("rejected")
    corner = root / "corner.pdf"  # needs about a 5 % reduction at 2.5 degrees
    corner.write_bytes(image_page(lambda image: (center_block(image), corner_note(image))))
    good = root / "good.pdf"  # fits as a pure rotation
    good.write_bytes(simulate(sheet(5), [Distortion(skew_degrees=2.5)]))
    native = root / "native.pdf"  # not a scan: page_class
    native.write_bytes(sheet(5))
    return corner, good, native


def layout(*pages):
    return LayoutV2(schema_version="layout/2", outputs=(LayoutOutputV2(pages=pages),))


def test_all_rejected_pages_are_listed_with_indices_and_reasons(inputs):
    with pytest.raises(DeskewRejectedError) as excinfo:
        create_batch_plan(
            list(inputs), layout("1:1@180~2.50", "2:1~2.50", "3:1~2.50"), min_fit_scale=0.98
        )
    error = excinfo.value
    assert error.rejected == (
        RejectedDeskew("1:1@180~2.50", 1, 1, "truncation"),
        RejectedDeskew("3:1~2.50", 1, 3, "page_class"),
    )
    message = str(error)
    assert message.startswith("Layout deskew for 1:1@180~2.50 rejected: ")
    assert "pt outside the CropBox" in message and "1 more page(s) were rejected too." in message
    assert "/" not in message.split("rejected:")[1].replace("(q/Q)", "")  # no file paths


def test_a_single_rejection_has_the_historic_message_without_a_count(inputs):
    with pytest.raises(DeskewRejectedError) as excinfo:
        create_batch_plan(list(inputs), layout("1:1", "2:1~2.50", "3:1~2.50"))
    assert excinfo.value.rejected == (RejectedDeskew("3:1~2.50", 1, 3, "page_class"),)
    assert str(excinfo.value) == (
        "Layout deskew for 3:1~2.50 rejected: deskew applies only to scanned or hybrid pages."
    )


def test_second_output_is_addressed_by_its_own_indices(inputs):
    layout_two = LayoutV2(
        schema_version="layout/2",
        outputs=(
            LayoutOutputV2(pages=("1:1", "2:1~2.50")),
            LayoutOutputV2(pages=("2:1+copy", "3:1~2.50")),
        ),
    )
    with pytest.raises(DeskewRejectedError) as excinfo:
        create_batch_plan(list(inputs), layout_two)
    assert [(r.output_index, r.page_index) for r in excinfo.value.rejected] == [(2, 2)]


def test_core_exports_the_structured_rejection():
    from iceshelf_capture import core

    assert core.DeskewRejectedError is DeskewRejectedError
    assert core.RejectedDeskew is RejectedDeskew
    assert {"DeskewRejectedError", "RejectedDeskew"} <= set(core.__all__)
    assert list(core.__all__) == sorted(core.__all__)


def test_other_errors_stay_plain_capture_errors(inputs):
    with pytest.raises(CaptureError) as excinfo:
        create_batch_plan(list(inputs), layout("9:1~2.50"))
    assert type(excinfo.value) is CaptureError and "does not exist" in str(excinfo.value)
    assert issubclass(DeskewRejectedError, CaptureError)


def test_cli_exit_code_and_message_keep_their_shape(inputs, tmp_path):
    layout_file = tmp_path / "layout.json"
    layout_file.write_text(
        json.dumps(
            {
                "schema_version": "layout/2",
                "outputs": [{"pages": ["1:1~2.50", "2:1", "3:1~2.50"]}],
            }
        )
    )
    corner, _, native = inputs
    result = CliRunner().invoke(
        app,
        [
            "plan",
            "compose",
            "--input",
            str(corner),
            "--input",
            str(inputs[1]),
            "--input",
            str(native),
            "--layout",
            str(layout_file),
            "--min-fit-scale",
            "0.98",
            "--output",
            str(tmp_path / "plan.json"),
        ],
    )
    assert result.exit_code == 1 and result.stdout == ""
    (error,) = [line for line in result.stderr.splitlines() if line.startswith("Error:")]
    assert error.startswith("Error: Layout deskew for 1:1~2.50 rejected: ")
    assert error.endswith(" 1 more page(s) were rejected too.")
    assert not (tmp_path / "plan.json").exists()


def test_the_structured_rejection_survives_pickling(inputs):
    with pytest.raises(DeskewRejectedError) as excinfo:
        create_batch_plan(
            list(inputs), layout("1:1@180~2.50", "2:1~2.50", "3:1~2.50"), min_fit_scale=0.98
        )
    copy = pickle.loads(pickle.dumps(excinfo.value))
    assert type(copy) is DeskewRejectedError
    assert copy.rejected == excinfo.value.rejected and str(copy) == str(excinfo.value)


@pytest.mark.parametrize(
    "pages",
    [
        pytest.param(lambda pages: (), id="missing"),
        pytest.param(lambda pages: pages + pages, id="duplicate"),
        pytest.param(
            lambda pages: (pages[0].model_copy(update={"scale": 0.96}),), id="below-caller-floor"
        ),
    ],
)
def test_compose_rejects_invalid_worker_results(inputs, monkeypatch, pages):
    real = batch_compose.run_worker

    def tampered(request, **kwargs):
        response = real(request, **kwargs)
        if request.operation != "deskew_check":
            return response
        result = response.result.model_copy(update={"pages": pages(response.result.pages)})
        return response.model_copy(update={"result": result})

    monkeypatch.setattr(batch_compose, "run_worker", tampered)
    with pytest.raises(IsolationError, match="WORKER_PROTOCOL"):
        create_batch_plan([inputs[1]], layout("1:1~2.50"), min_fit_scale=0.98)
