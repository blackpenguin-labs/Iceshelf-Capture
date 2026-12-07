"""Optional-content preservation through real plan/2–4 Apply and fresh-worker checks."""

import io
import json

import pikepdf
import pytest
from pikepdf import Array, Dictionary, Name

from iceshelf_capture import limits
from iceshelf_capture.batch_compose import create_batch_plan, parse_layout
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.errors import CaptureError, IsolationError
from iceshelf_capture.execution import apply_plan
from iceshelf_capture.feature_verification import verify_output
from iceshelf_capture.planning import create_plan
from iceshelf_capture.worker_runner import inventory_snapshot_result
from tests.deskew_fixtures import center_block, tiny_page
from tests.optional_content_helpers import assert_visibility, layered_pdf, rendered_pixels


def test_plan2_reorder_and_exclude(tmp_path):
    source = layered_pdf(tmp_path / "layers.pdf", base="/OFF")
    original = source.read_bytes()
    for label, kwargs in (
        ("reorder", {"order": (2, 1)}),
        ("exclude", {"order": (2,), "exclusions": ((1, "not needed"),)}),
    ):
        plan = create_plan(source, (), **kwargs)
        output = tmp_path / label
        apply_plan(plan, source, output)
        for n in range(len(plan.output_mapping)):
            assert_visibility(output / "result.pdf", n)
        report = json.loads((output / "features.json").read_bytes())
        assert report["schema_version"] == "feature-report/5"
        assert [r["feature"] for r in report["removed"]] == ["optional_content_configs"]
        with pikepdf.open(output / "result.pdf") as pdf:
            props = pdf.Root.OCProperties
            assert "/Configs" not in props
            assert props.D.BaseState == Name.ON
            assert len(props.D.OFF) == 1 and str(props.D.OFF[0].Name) == "Hidden"
            assert str(props.D.Order[0]) == "Layers"
            assert str(props.D.Order[2][0]) == "Nested"
            assert len(props.D.RBGroups[0]) == 2
            assert props.D.Locked[0].objgen == props.D.OFF[0].objgen
            assert "/Usage" in props.OCGs[0] and len(props.D.AS[0].OCGs) == 2
    assert source.read_bytes() == original


def test_split_merge_and_explicit_copy(tmp_path):
    sources = [layered_pdf(tmp_path / f"layers-{k}.pdf") for k in range(2)]
    layout = parse_layout(
        json.dumps(
            {
                "schema_version": "layout/1",
                "outputs": [{"pages": ["2:2", "1:1", "1:1+copy"]}, {"pages": ["1:2", "2:1"]}],
            }
        ).encode()
    )
    plan = create_batch_plan(sources, layout)
    output = tmp_path / "out"
    apply_batch_plan(plan, sources, output)
    for name, count in (("result-1.pdf", 3), ("result-2.pdf", 2)):
        for n in range(count):
            assert_visibility(output / name, n)
        with pikepdf.open(output / name) as pdf:
            props = pdf.Root.OCProperties
            assert len(props.OCGs) == 4 and len(props.D.OFF) == 2
            assert len(props.D.Order) == 6  # Concatenated, no synthetic parent.
    assert (output / "COMPLETE").exists()


def test_plan4_actual_deskew_preserves_layer_visibility(tmp_path):
    layered = layered_pdf(tmp_path / "layers.pdf")
    source = tmp_path / "scan.pdf"
    with (
        pikepdf.open(layered) as pdf,
        pikepdf.open(io.BytesIO(tiny_page(lambda image: center_block(image, size=20)))) as scan,
    ):
        del pdf.pages[1]
        page = pdf.pages[0]
        # copy_foreign needs an indirect object; copy the whole source resource dictionary.
        resources = pdf.copy_foreign(scan.make_indirect(scan.pages[0].Resources))
        page.Resources.XObject = resources.XObject
        page.Contents = Array([pdf.copy_foreign(scan.pages[0].Contents), page.Contents])
        pdf.save(source)
    layout = parse_layout(b'{"schema_version":"layout/2","outputs":[{"pages":["1:1~1.00"]}]}')
    plan = create_batch_plan([source], layout)
    output = tmp_path / "deskew"
    manifest = apply_batch_plan(plan, [source], output)
    assert manifest.outputs[0].pages[0].deskew is not None
    visible, hidden = rendered_pixels(output / "result-1.pdf")
    assert max(visible) < 10
    # Deskew interpolates the white JPEG scan beneath the layers; red stays absent.
    assert min(hidden) > 245 and max(hidden) - min(hidden) < 3


@pytest.mark.parametrize("version", [3, 4])
def test_conflicting_default_intent_fails_before_complete(tmp_path, version):
    sources = [
        layered_pdf(tmp_path / "view.pdf"),
        layered_pdf(tmp_path / "design.pdf", intent="/Design"),
    ]
    layout = parse_layout(
        json.dumps(
            {
                "schema_version": f"layout/{1 if version == 3 else 2}",
                "outputs": [{"pages": ["1:1", "1:2", "2:1", "2:2"]}],
            }
        ).encode()
    )
    plan = create_batch_plan(sources, layout)
    with pytest.raises(CaptureError, match="Intent"):
        apply_batch_plan(plan, sources, tmp_path / "out")
    assert not (tmp_path / "out" / "COMPLETE").exists()


def test_conflicting_list_mode_fails_before_complete(tmp_path):
    first = layered_pdf(tmp_path / "first.pdf")
    fixture = layered_pdf(tmp_path / "fixture.pdf")
    second = tmp_path / "second.pdf"
    with pikepdf.open(fixture) as pdf:
        pdf.Root.OCProperties.D.ListMode = Name.VisiblePages
        pdf.save(second)
    layout = parse_layout(
        b'{"schema_version":"layout/1","outputs":[{"pages":["1:1","1:2","2:1","2:2"]}]}'
    )
    plan = create_batch_plan([first, second], layout)
    with pytest.raises(CaptureError, match="ListMode"):
        apply_batch_plan(plan, [first, second], tmp_path / "out")
    assert not (tmp_path / "out" / "COMPLETE").exists()


def test_inherited_properties_reachable_after_reorder_and_split(tmp_path):
    fixture = layered_pdf(tmp_path / "fixture.pdf")
    source = tmp_path / "inherited.pdf"
    with pikepdf.open(fixture) as pdf:
        pdf.pages[0].obj.Parent.Resources = pdf.pages[0].Resources
        for page in pdf.pages:
            del page.obj.Resources
        pdf.save(source)
    with pikepdf.open(source, inherit_page_attributes=False) as pdf:
        assert all("/Resources" not in page.obj for page in pdf.pages)
        assert "/Properties" in pdf.pages[0].obj.Parent.Resources
    observed = inventory_snapshot_result(source.read_bytes(), mode=limits.DEFAULT_MODE)
    assert all(page.groups == (0, 1) for page in observed.optional_content.pages)
    plan = create_plan(source, (), order=(2, 1))
    apply_plan(plan, source, tmp_path / "reorder")
    layout = parse_layout(
        b'{"schema_version":"layout/1","outputs":[{"pages":["1:2"]},{"pages":["1:1"]}]}'
    )
    batch = create_batch_plan([source], layout)
    apply_batch_plan(batch, [source], tmp_path / "split")
    for path, count in (
        (tmp_path / "reorder/result.pdf", 2),
        (tmp_path / "split/result-1.pdf", 1),
        (tmp_path / "split/result-2.pdf", 1),
    ):
        for n in range(count):
            assert_visibility(path, n)
        with pikepdf.open(path) as pdf:
            assert len(pdf.Root.OCProperties.OCGs) == 2
            assert all(len(page.Resources.Properties) == 2 for page in pdf.pages)


@pytest.mark.parametrize("keep_target", [False, True])
def test_optional_content_on_deliberately_removed_dead_link(tmp_path, keep_target):
    fixture = layered_pdf(tmp_path / "layers.pdf")
    source = tmp_path / "link.pdf"
    with pikepdf.open(fixture) as pdf:
        for page in pdf.pages:
            page.Resources = Dictionary()
            page.Contents = pdf.make_stream(b"")
        pdf.pages[0].Annots = Array(
            [
                Dictionary(
                    Subtype=Name.Link,
                    Rect=Array([10, 10, 20, 20]),
                    Dest=Array([pdf.pages[1].obj, Name.Fit]),
                    OC=pdf.Root.OCProperties.OCGs[1],
                )
            ]
        )
        pdf.save(source)
    plan = create_plan(
        source,
        (),
        order=(1, 2) if keep_target else (1,),
        exclusions=() if keep_target else ((2, "not needed"),),
    )
    output = tmp_path / "out"
    apply_plan(plan, source, output)
    with pikepdf.open(output / "result.pdf") as pdf:
        assert ("/OCProperties" in pdf.Root) == keep_target
        assert len(pdf.pages[0].Annots) == int(keep_target)
    assert (output / "COMPLETE").exists()


def test_reference_sites_rebase_annotations_after_dead_link_removal(tmp_path):
    fixture = layered_pdf(tmp_path / "fixture.pdf")
    source = tmp_path / "links.pdf"
    with pikepdf.open(fixture) as pdf:
        group = pdf.Root.OCProperties.OCGs[1]
        pdf.pages[0].Annots = Array(
            [
                Dictionary(
                    Subtype=Name.Link,
                    Rect=Array([0, 0, 5, 5]),
                    Dest=Array([pdf.pages[1].obj, Name.Fit]),
                ),
                Dictionary(
                    Subtype=Name.Link,
                    Rect=Array([5, 5, 10, 10]),
                    OC=group,
                    Dest=Array([pdf.pages[0].obj, Name.Fit]),
                ),
                Dictionary(Subtype=Name.Text, Rect=Array([10, 10, 15, 15]), OC=group),
            ]
        )
        pdf.save(source)
    plan = create_plan(source, (), order=(1,), exclusions=((2, "not needed"),))
    apply_plan(plan, source, tmp_path / "out")
    assert (tmp_path / "out/COMPLETE").exists()
    with pikepdf.open(tmp_path / "out/result.pdf") as pdf:
        assert len(pdf.pages[0].Annots) == 2
        assert all("/OC" in annotation for annotation in pdf.pages[0].Annots)


def test_shared_large_membership_evidence_overflow_is_policy_rejection(tmp_path):
    fixture = layered_pdf(tmp_path / "fixture.pdf")
    source = tmp_path / "shared.pdf"
    with pikepdf.open(fixture) as pdf:
        group = pdf.Root.OCProperties.OCGs[1]
        member = pdf.make_indirect(
            Dictionary(Type=Name.OCMD, VE=Array([Name.Or, *([group] * 2500)]))
        )
        pdf.pages[0].Resources.Properties.Member = member
        for _ in range(78):
            pdf.pages.append(pdf.pages[0])
        pdf.save(source)
    assert source.stat().st_size < 100_000
    observed = inventory_snapshot_result(source.read_bytes(), mode=limits.DEFAULT_MODE)
    assert observed.optional_content is None
    assert observed.features.optional_content_problem == "invalid_or_unbounded"
    with pytest.raises(CaptureError, match="optional content.*malformed, ambiguous"):
        create_plan(source, (), order=tuple(range(1, 81)))


@pytest.mark.parametrize("variant", ["missing", "unchanged", "overlap"])
def test_invalid_optional_content_is_rejected_at_policy_gate(tmp_path, variant):
    fixture = layered_pdf(tmp_path / "layers.pdf")
    source = tmp_path / "invalid.pdf"
    with pikepdf.open(fixture) as pdf:
        if variant == "missing":
            del pdf.Root.OCProperties
        elif variant == "unchanged":
            pdf.Root.OCProperties.D.BaseState = Name.Unchanged
        else:
            pdf.Root.OCProperties.D.ON = Array([pdf.Root.OCProperties.OCGs[1]])
        pdf.save(source)
    before = source.read_bytes()
    with pytest.raises(CaptureError, match="optional content.*malformed, ambiguous"):
        create_plan(source, (), order=(1, 2))
    assert source.read_bytes() == before


@pytest.mark.parametrize(
    "tamper",
    [
        "off",
        "catalog",
        "usage",
        "membership",
        "properties_swap",
        "annotations_swap",
        "xobjects_swap",
        "ocmd_retarget",
    ],
)
def test_fresh_worker_tampered_optional_content_is_output_invalid(tmp_path, tamper):
    fixture = layered_pdf(tmp_path / "layers.pdf")
    source = tmp_path / "references.pdf"
    with pikepdf.open(fixture) as pdf:
        groups = pdf.Root.OCProperties.OCGs
        page = pdf.pages[0]
        page.Annots = Array(
            [Dictionary(Subtype=Name.Text, Rect=Array([0, 0, 5, 5]), OC=group) for group in groups]
        )
        forms = []
        for group in groups:
            form = pdf.make_stream(b"")
            form.Subtype, form.OC = Name.Form, group
            forms.append(form)
        page.Resources.XObject = Dictionary(A=forms[0], B=forms[1])
        page.Resources.Properties.Member = pdf.make_indirect(
            Dictionary(Type=Name.OCMD, OCGs=Array([groups[1]]), P=Name.AnyOn)
        )
        pdf.save(source)
    plan = create_plan(source, (), order=(1, 2))
    output = tmp_path / "out"
    apply_plan(plan, source, output)
    altered = tmp_path / "altered.pdf"
    with pikepdf.open(output / "result.pdf") as pdf:
        props = pdf.Root.OCProperties
        if tamper == "off":
            props.D.OFF = Array()
        elif tamper == "catalog":
            props.OCGs = Array([props.OCGs[0]])
        elif tamper == "usage":
            del props.OCGs[0].Usage
        elif tamper == "membership":
            pdf.pages[0].Resources.Properties.On = props.OCGs[1]
        elif tamper == "properties_swap":
            resources = pdf.pages[0].Resources.Properties
            resources.On, resources.Off = resources.Off, resources.On
        elif tamper == "annotations_swap":
            annotations = pdf.pages[0].Annots
            annotations[0].OC, annotations[1].OC = annotations[1].OC, annotations[0].OC
        elif tamper == "xobjects_swap":
            forms = pdf.pages[0].Resources.XObject
            forms.A.OC, forms.B.OC = forms.B.OC, forms.A.OC
        else:
            pdf.pages[0].Resources.Properties.Member.OCGs = Array([props.OCGs[0]])
        pdf.save(altered)
    original = inventory_snapshot_result(source.read_bytes(), mode=limits.DEFAULT_MODE)
    checked = inventory_snapshot_result(
        altered.read_bytes(), mode=limits.DEFAULT_MODE, operation="verify"
    )
    with pytest.raises(IsolationError, match="OUTPUT_INVALID"):
        verify_output(checked, [original], ((0, 1), (0, 2)), rewrite_only=False)
