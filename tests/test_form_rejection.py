"""Form-plan rejections surface through the real CLI at plan creation and at Apply."""

import json
import shutil

import pytest
from pikepdf import Dictionary, Name, String
from typer.testing import CliRunner

from iceshelf_capture.cli import app
from tests.form_acceptance_helpers import acceptance_form
from tests.form_helpers import attach, blank, save, widget
from tests.form_pdfium import read_form

RUNNER = CliRunner()


@pytest.fixture
def source(tmp_path):
    return acceptance_form(tmp_path / "form.pdf")


def layout_file(tmp_path, *outputs, version="layout/1"):
    path = tmp_path / "layout.json"
    path.write_text(
        json.dumps({"schema_version": version, "outputs": [{"pages": o} for o in outputs]})
    )
    return path


def compose(tmp_path, sources, layout, name="plan.json"):
    arguments = ["plan", "compose", "--layout", str(layout), "--output", str(tmp_path / name)]
    for path in sources:
        arguments += ["--input", str(path)]
    return RUNNER.invoke(app, arguments)


ALL = ["1:1", "1:2", "1:3", "1:4", "1:5"]


def test_repeated_page_with_widgets_is_rejected_at_plan_creation(source, tmp_path):
    layout = layout_file(tmp_path, [*ALL, "1:1+copy"])
    result = compose(tmp_path, [source], layout)
    assert result.exit_code == 1, result.output
    assert "Page 1 of input 1 has form fields and is used more than once" in result.output
    assert not (tmp_path / "plan.json").exists()


def test_merge_collision_is_rejected_at_plan_creation_and_apply(source, tmp_path):
    twin = tmp_path / "twin.pdf"
    shutil.copy(source, twin)
    layout = layout_file(tmp_path, [*ALL, "2:1", "2:2", "2:3", "2:4", "2:5"])
    result = compose(tmp_path, [source, twin], layout)
    assert result.exit_code == 1, result.output
    assert "Input 1 and input 2 contain form fields with the same name" in result.output.replace(
        "\n", " "
    )
    assert not (tmp_path / "plan.json").exists()
    # The same inputs without the collision (each form in its own output) compose and apply.
    ok = layout_file(tmp_path, ALL, ["2:1", "2:2", "2:3", "2:4", "2:5"])
    assert compose(tmp_path, [source, twin], ok).exit_code == 0
    applied = RUNNER.invoke(
        app,
        [
            "apply",
            str(tmp_path / "plan.json"),
            "--input",
            str(source),
            "--input",
            str(twin),
            "--output-dir",
            str(tmp_path / "out"),
        ],
    )
    assert applied.exit_code == 0, applied.output
    assert (tmp_path / "out" / "COMPLETE").exists()
    assert read_form(tmp_path / "out" / "result-2.pdf") == read_form(twin)


def test_split_radio_group_is_rejected_for_plan_2(source, tmp_path):
    result = RUNNER.invoke(
        app,
        [
            "plan",
            "create",
            str(source),
            "--exclude",
            "3:gone",
            "--output",
            str(tmp_path / "p.json"),
        ],
    )
    assert result.exit_code == 1, result.output
    assert "cannot be split" in result.output.replace("\n", " ")
    assert not (tmp_path / "p.json").exists()


def test_deskew_of_a_page_with_widgets_is_rejected(source, tmp_path):
    layout = layout_file(tmp_path, ["1:1~2.0", *ALL[1:]], version="layout/2")
    result = compose(tmp_path, [source], layout)
    assert result.exit_code == 1, result.output
    assert "cannot be deskewed" in result.output.replace("\n", " ")


def test_cli_composes_a_form_and_the_reader_agrees(source, tmp_path):
    layout = layout_file(tmp_path, ["1:3", "1:2", "1:1", "1:5", "1:4"])
    assert compose(tmp_path, [source], layout).exit_code == 0
    applied = RUNNER.invoke(
        app,
        [
            "apply",
            str(tmp_path / "plan.json"),
            "--input",
            str(source),
            "--output-dir",
            str(tmp_path / "out"),
        ],
    )
    assert applied.exit_code == 0, applied.output
    before, after = read_form(source), read_form(tmp_path / "out" / "result-1.pdf")
    assert after == [before[2], before[1], before[0], before[4], before[3]]


MARKER = "SYNTHETIC-CONTENT-MARKER"


def resource_form(path, field_name, category, resource_name, base_font):
    """One page with one text widget and a /DR resource whose names come from the document."""
    pdf = blank(1)
    text = widget(pdf, 1, T=String(field_name), FT=Name.Tx)
    font = Dictionary(Type=Name.Font, BaseFont=Name(base_font))
    attach(pdf, text, DR=Dictionary({category: Dictionary({resource_name: font})}))
    return save(pdf, path)


@pytest.mark.parametrize(
    ("category", "resource_name", "shown"),
    [
        ("/Font", f"/{MARKER}", "category /Font differently"),
        (f"/{MARKER}", "/Helv", "category (other) differently"),
    ],
)
def test_conflicting_default_resources_never_echo_document_names(
    tmp_path, category, resource_name, shown
):
    sources = [
        resource_form(tmp_path / "a.pdf", "A", category, resource_name, "/Helvetica"),
        resource_form(tmp_path / "b.pdf", "B", category, resource_name, "/Courier"),
    ]
    layout = layout_file(tmp_path, ["1:1", "2:1"])
    result = compose(tmp_path, sources, layout)
    assert result.exit_code == 1, result.output
    assert result.stdout == ""
    assert shown in " ".join(result.stderr.split())
    assert MARKER not in result.stderr
    assert not (tmp_path / "plan.json").exists()
