"""Remove-with-warning evidence, exact geometry, and explicit-link preservation."""

import pikepdf
import pytest

from iceshelf_capture import limits
from iceshelf_capture.batch_compose import create_batch_plan, parse_layout
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.execution import apply_plan
from iceshelf_capture.models_features import FeatureReportV5
from iceshelf_capture.planning import create_plan
from iceshelf_capture.publication import canonical_json
from iceshelf_capture.status import run_status
from iceshelf_capture.worker_runner import inventory_snapshot_result
from tests.feature_removal_helpers import linked_pdf, removal_pdf, shared_link_pdf

CASES = [
    ("structure_tree", {"structure_tree"}),
    ("marked", {"structure_tree"}),
    ("embedded_files", {"embedded_files"}),
    ("af", {"embedded_files"}),
    ("javascript", {"javascript"}),
    ("open_js", {"javascript", "open_action"}),
    ("aa_js", {"javascript"}),
    ("open_action", {"open_action"}),
    ("outlines", set()),
    ("named_destinations", {"named_destinations"}),
    ("legacy_dests", {"named_destinations"}),
    ("page_labels", {"page_labels"}),
    ("output_intents", {"output_intents"}),
    ("metadata", {"metadata"}),
    ("info", {"metadata"}),
    ("pdfa_attribute", {"metadata", "pdfa_claim"}),
    ("struct_parents", {"structure_tree"}),
]


def inventory(path):
    return inventory_snapshot_result(path.read_bytes(), mode=limits.DEFAULT_MODE)


def report_at(output):
    data = (output / "features.json").read_bytes()
    report = FeatureReportV5.model_validate_json(data)
    assert data == canonical_json(report.model_dump(mode="json")) + b"\n"
    return report


def apply_version(version, source, output, *, layout=None):
    if version <= 2:
        plan = create_plan(source, ((1, 90),), exclusions=() if version == 2 else None)
        apply_plan(plan, source, output)
        names = ["result.pdf"]
    else:
        layout = layout or parse_layout(
            b'{"schema_version":"layout/1","outputs":[{"pages":["1:1","1:2"]}]}'
        )
        plan = create_batch_plan([source], layout)
        apply_batch_plan(plan, [source], output)
        names = [o.file_name for o in plan.outputs]
    return plan, names


@pytest.mark.parametrize("version", [2, 3])
@pytest.mark.parametrize(("variant", "expected"), CASES)
def test_removed_features_are_reported_and_verified(tmp_path, version, variant, expected):
    source = removal_pdf(tmp_path / "source.pdf", variant)
    original = source.read_bytes()
    output = tmp_path / "run"
    plan, names = apply_version(version, source, output)
    report = report_at(output)
    assert report.schema_version == "feature-report/5"
    assert report.plan_digest == plan.plan_digest
    assert report.inputs == (inventory(source).features,)
    assert {r.feature for r in report.removed} == expected
    assert all(
        r.input_index == 0 and r.output_file == names[0] and not r.output_pages
        for r in report.removed
    )
    features = inventory(output / names[0]).features
    for key in (
        "structure_tree",
        "embedded_files",
        "javascript",
        "open_action",
        "outlines",
        "named_destinations",
        "page_labels",
        "output_intents",
        "metadata",
        "pdfa_claim",
    ):
        assert getattr(features, key) == (key == "outlines" and variant == "outlines")
    assert features.struct_parent_pages == ()
    assert run_status(output).state == "complete"
    assert "features.json" in run_status(output).published
    assert source.read_bytes() == original


@pytest.mark.parametrize(
    "claim_form",
    ["pdfa_element", "pdfa_attribute", "pdfa_alt_element", "pdfa_alt_attribute", "pdfa_default_ns"],
)
@pytest.mark.parametrize("info", [False, True])
def test_rewrite_removes_only_the_pdfa_metadata_claim(tmp_path, claim_form, info):
    variants = [
        claim_form,
        "outlines",
        "page_labels",
        "embedded_files",
        "open_js",
        "structure_tree",
    ]
    if info:
        variants.append("info")
    source = removal_pdf(tmp_path / "source.pdf", *variants)
    before = inventory(source).features
    output = tmp_path / "run"
    apply_version(1, source, output)
    after = inventory(output / "result.pdf").features
    assert after.model_dump(exclude={"source"}) == {
        **before.model_dump(exclude={"source"}),
        "pdfa_claim": False,
        "metadata": info,
    }
    assert {r.feature for r in report_at(output).removed} == (
        {"pdfa_claim"} if info else {"pdfa_claim", "metadata"}
    )
    with pikepdf.open(output / "result.pdf") as pdf:
        assert "/Metadata" not in pdf.Root
        assert all(
            key in pdf.Root
            for key in ("/Outlines", "/PageLabels", "/Names", "/OpenAction", "/StructTreeRoot")
        )


@pytest.mark.parametrize("style", ["dest", "goto", "next", "next_array"])
def test_dead_cross_output_link_removed_and_surviving_link_remapped(tmp_path, style):
    source = linked_pdf(tmp_path / "source.pdf", style)
    layout = parse_layout(
        b'{"schema_version":"layout/1","outputs":[{"pages":["1:2","1:1"]},{"pages":["1:3"]}]}'
    )
    output = tmp_path / "run"
    apply_version(3, source, output, layout=layout)
    report = report_at(output)
    assert [(r.feature, r.output_file, r.output_pages) for r in report.removed] == [
        ("dead_links", "result-1.pdf", (2,))
    ]
    checked = inventory(output / "result-1.pdf")
    assert checked.page_links == ((), ((1,),))
    assert checked.features.dead_link_pages == ()
    with pikepdf.open(output / "result-1.pdf") as pdf:
        assert len(pdf.pages[1].obj.Annots) == 1


@pytest.mark.parametrize("style", ["dest", "goto", "next", "next_array"])
def test_copied_page_links_use_first_occurrence_and_report_each_dead_copy(tmp_path, style):
    source = linked_pdf(tmp_path / "source.pdf", style, targets=(1, 3))
    original = source.read_bytes()
    layout = parse_layout(
        b'{"schema_version":"layout/1","outputs":[{"pages":["1:2","1:1","1:1+copy"]},{"pages":["1:3"]}]}'
    )
    output = tmp_path / "run"
    plan, _ = apply_version(3, source, output, layout=layout)
    assert plan.schema_version == "plan/3"
    assert [p.is_copy for p in plan.outputs[0].pages] == [False, False, True]
    checked = inventory(output / "result-1.pdf")
    assert checked.page_links == ((), ((2,),), ((2,),))
    assert checked.features.dead_link_pages == ()
    with pikepdf.open(output / "result-1.pdf") as pdf:
        assert [len(page.obj.get("/Annots", ())) for page in pdf.pages] == [0, 1, 1]
    assert [
        (r.feature, r.input_index, r.output_file, r.output_pages) for r in report_at(output).removed
    ] == [("dead_links", 0, "result-1.pdf", (2, 3))]
    assert source.read_bytes() == original


@pytest.mark.parametrize("operation", ["reorder", "split"])
def test_shared_indirect_link_annotation_survives_or_is_removed_per_output(tmp_path, operation):
    source = shared_link_pdf(tmp_path / "source.pdf")
    original = source.read_bytes()
    with pikepdf.open(source) as pdf:
        assert pdf.pages[0].obj.Annots[0].objgen != (0, 0)
        assert pdf.pages[0].obj.Annots[0].objgen == pdf.pages[1].obj.Annots[0].objgen
    output = tmp_path / "run"
    if operation == "reorder":
        plan = create_plan(source, order=(2, 1, 3))
        apply_plan(plan, source, output)
        assert inventory(output / "result.pdf").page_links == (((2,),), ((2,),), ())
        with pikepdf.open(output / "result.pdf") as pdf:
            for page in pdf.pages[:2]:
                assert len(page.obj.Annots) == 1
                assert page.obj.Annots[0].Dest[0].objgen == pdf.pages[1].obj.objgen
        assert report_at(output).removed == ()
    else:
        layout = parse_layout(
            b'{"schema_version":"layout/1","outputs":[{"pages":["1:2"]},{"pages":["1:1","1:3"]}]}'
        )
        apply_version(3, source, output, layout=layout)
        assert inventory(output / "result-1.pdf").page_links == ((),)
        assert inventory(output / "result-2.pdf").page_links == (((1,),), ())
        with pikepdf.open(output / "result-1.pdf") as pdf:
            assert len(pdf.pages[0].obj.Annots) == 0
        with pikepdf.open(output / "result-2.pdf") as pdf:
            assert len(pdf.pages[0].obj.Annots) == 1
            assert pdf.pages[0].obj.Annots[0].Dest[0].objgen == pdf.pages[0].obj.objgen
        assert [
            (r.feature, r.input_index, r.output_file, r.output_pages)
            for r in report_at(output).removed
        ] == [("dead_links", 0, "result-1.pdf", (1,))]
    assert source.read_bytes() == original


@pytest.mark.parametrize("version", [1, 2, 3, 4])
def test_geometry_including_inherited_boxes_is_preserved(tmp_path, version):
    source = removal_pdf(tmp_path / "source.pdf", "inherited_geometry")
    layout = (
        parse_layout(b'{"schema_version":"layout/2","outputs":[{"pages":["1:2","1:1"]}]}')
        if version == 4
        else None
    )
    output = tmp_path / "run"
    _, names = apply_version(version, source, output, layout=layout)
    assert inventory(output / names[0]).geometry == inventory(source).geometry


def test_report_includes_only_inputs_contributing_to_each_output(tmp_path):
    first = removal_pdf(tmp_path / "first.pdf", "outlines")
    second = removal_pdf(tmp_path / "second.pdf", "info")
    layout = parse_layout(
        b'{"schema_version":"layout/1","outputs":[{"pages":["1:1","2:1"]},{"pages":["2:2"]}],"exclusions":[{"page":"1:2","reason":"omit"}]}'
    )
    output = tmp_path / "run"
    plan = create_batch_plan([first, second], layout)
    apply_batch_plan(plan, [first, second], output)
    assert [(r.output_file, r.input_index, r.feature) for r in report_at(output).removed] == [
        ("result-1.pdf", 1, "metadata"),
        ("result-2.pdf", 1, "metadata"),
    ]


def test_actual_deskew_composes_and_verifies_permitted_cleanup(tmp_path):
    import io

    from test_deskew_apply import layout, scan_bytes

    from tests.feature_helpers import add_feature

    source = tmp_path / "scan.pdf"
    with pikepdf.open(io.BytesIO(scan_bytes())) as pdf:
        add_feature(pdf, "structure_tree")
        add_feature(pdf, "outlines")
        add_feature(pdf, "pdfa_attribute")
        pdf.pages[0].obj.StructParents = 4
        pdf.save(source, fix_metadata_version=False)
    output = tmp_path / "run"
    plan = create_batch_plan([source], layout())
    manifest = apply_batch_plan(plan, [source], output)
    assert manifest.outputs[0].pages[0].deskew is not None
    assert inventory(output / "result-1.pdf").geometry == inventory(source).geometry
    assert {r.feature for r in report_at(output).removed} == {
        "structure_tree",
        "metadata",
        "pdfa_claim",
    }
