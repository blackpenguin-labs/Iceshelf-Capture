"""Public composition rejects cross-output annotation and article dependencies."""

import pikepdf
import pytest
from pikepdf import Array, Dictionary, Name, String

from iceshelf_capture.batch_compose import batch_plan_from_inventories, create_batch_plan
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.execution import apply_plan
from iceshelf_capture.models_batch import Layout, LayoutV2
from iceshelf_capture.planning import create_plan, plan_from_inventory
from iceshelf_capture.worker_runner import inventory_snapshot_result
from tests.form_helpers import blank, save

SECRET = "ExcludedAnnotationSecret74"


def annotation(pdf, number, subtype=Name.Text, **entries):
    annot = pdf.make_indirect(
        Dictionary(Type=Name.Annot, Subtype=subtype, Rect=Array([0, 0, 5, 5]), **entries)
    )
    page = pdf.pages[number - 1].obj
    if "/Annots" not in page:
        page.Annots = Array()
    page.Annots.append(annot)
    return annot


def fixture(path, kind="reply", target_page=2):
    with blank(2) as pdf:
        first = annotation(pdf, 1, Name.Popup if kind == "parent" else Name.Text)
        target = annotation(pdf, target_page, Contents=String(SECRET))
        if kind == "link":
            target.Subtype = Name.Link
        if kind == "orphan":
            pdf.pages[target_page - 1].Annots = Array()
        if kind in ("reply", "link", "orphan"):
            first.IRT = target
        elif kind == "popup":
            target.Subtype = Name.Popup
            first.Popup = target
        elif kind == "parent":
            first.Parent = target
        elif kind == "page":
            first.P = pdf.pages[target_page - 1].obj
        elif kind == "article":
            thread = pdf.make_indirect(Dictionary())
            a = pdf.make_indirect(Dictionary(P=pdf.pages[0].obj, T=thread))
            b = pdf.make_indirect(Dictionary(P=pdf.pages[target_page - 1].obj))
            a.N, a.V, b.N, b.V = b, b, a, a
            thread.F = a
            pdf.pages[0].obj.B = Array([a])
            pdf.pages[target_page - 1].obj.B = Array([b])
            pdf.Root.Threads = Array([thread])
        return save(pdf, path)


@pytest.mark.parametrize(
    "kind,label",
    [
        ("reply", "reply"),
        ("popup", "popup"),
        ("parent", "popup"),
        ("link", "reply"),
        ("orphan", "reply"),
        ("page", "page reference"),
        ("article", "article thread"),
    ],
)
def test_exclusion_rejected_before_any_output_is_written(tmp_path, kind, label):
    source = fixture(tmp_path / "source.pdf", kind)
    original = source.read_bytes()
    with pytest.raises(CaptureError, match=rf"Input 1 page 1, output result.pdf page 1: {label}"):
        create_plan(source, order=(1,), exclusions=((2, "excluded"),))
    assert source.read_bytes() == original
    assert list(tmp_path.iterdir()) == [source]
    # Also reject a PDF-free plan at apply, after reading fresh source evidence.
    from iceshelf_capture import limits

    observed = inventory_snapshot_result(original, mode=limits.DEFAULT_MODE)
    plan = plan_from_inventory(observed.inventory, order=(1,), exclusions=((2, "excluded"),))
    with pytest.raises(CaptureError, match=label):
        apply_plan(plan, source, tmp_path / "out")
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("kind", ["reply", "popup", "parent", "page", "article"])
def test_dependencies_inside_reordered_output_are_accepted(tmp_path, kind):
    source = fixture(tmp_path / "source.pdf", kind)
    apply_plan(create_plan(source, order=(2, 1)), source, tmp_path / "out")
    assert (tmp_path / "out" / "COMPLETE").exists()


@pytest.mark.parametrize("kind", ["popup", "parent"])
def test_popup_pair_on_the_same_kept_page(tmp_path, kind):
    source = fixture(tmp_path / "source.pdf", kind, target_page=1)
    apply_plan(create_plan(source, order=(1,), exclusions=((2, "gone"),)), source, tmp_path / "out")
    assert (tmp_path / "out" / "COMPLETE").exists()


def layout(outputs, version="layout/1"):
    cls = Layout if version == "layout/1" else LayoutV2
    return cls.model_validate(
        {
            "schema_version": version,
            "outputs": tuple({"pages": tuple(pages)} for pages in outputs),
            "exclusions": (),
        }
    )


@pytest.mark.parametrize("version", ["layout/1", "layout/2"])
def test_split_reply_into_another_output_is_rejected(tmp_path, version):
    source = fixture(tmp_path / "source.pdf")
    with pytest.raises(CaptureError, match="reply"):
        create_batch_plan([source], layout([["1:1"], ["1:2"]], version))


def test_repeated_text_annotation_is_accepted_and_owned_by_each_occurrence(tmp_path):
    source = fixture(tmp_path / "source.pdf", target_page=1)
    plan = create_batch_plan([source], layout([["1:1", "1:1+copy", "1:2"]]))
    apply_batch_plan(plan, [source], tmp_path / "out")
    with pikepdf.open(tmp_path / "out" / "result-1.pdf") as pdf:
        first, second = pdf.pages[0], pdf.pages[1]
        assert first.Annots[0].objgen != second.Annots[0].objgen
        assert second.Annots[0].P.objgen == second.obj.objgen
    assert (tmp_path / "out" / "COMPLETE").exists()


@pytest.mark.parametrize(
    "kind",
    [
        "bad-irt",
        "foreign-page",
        "bead-no-page",
        "bad-chain",
        "bad-thread",
        "bad-previous",
    ],
)
def test_malformed_references_are_unsupported_at_plan_time(tmp_path, kind):
    source = fixture(
        tmp_path / "original.pdf",
        "article"
        if kind.startswith("bead") or kind in ("bad-chain", "bad-thread", "bad-previous")
        else "reply",
    )
    with pikepdf.open(source) as pdf:
        if kind == "bad-irt":
            pdf.pages[0].Annots[0].IRT = 42
        elif kind == "foreign-page":
            pdf.pages[0].Annots[0].P = pdf.make_indirect(Dictionary(Type=Name.Page))
        elif kind == "bead-no-page":
            del pdf.pages[0].B[0]["/P"]
        elif kind == "bad-thread":
            pdf.pages[0].B[0].N.T = pdf.make_indirect(Dictionary())
        elif kind == "bad-previous":
            pdf.pages[0].B[0].V = pdf.make_indirect(Dictionary())
        else:
            pdf.pages[0].B[0].N = 42
        source = save(pdf, tmp_path / "malformed.pdf")
    with pytest.raises(CaptureError, match="unsupported target"):
        create_plan(source, order=(2, 1))


def test_batch_apply_rechecks_references_from_inventory_only_plan(tmp_path):
    from iceshelf_capture import limits

    source = fixture(tmp_path / "source.pdf")
    observed = inventory_snapshot_result(source.read_bytes(), mode=limits.DEFAULT_MODE)
    plan = batch_plan_from_inventories([observed.inventory], layout([["1:1"], ["1:2"]]))
    with pytest.raises(CaptureError, match="reply"):
        apply_batch_plan(plan, [source], tmp_path / "out")
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("version", ["layout/1", "layout/2"])
def test_batch_reorder_keeps_reference_pair(tmp_path, version):
    source = fixture(tmp_path / "source.pdf")
    plan = create_batch_plan([source], layout([["1:2", "1:1"]], version))
    apply_batch_plan(plan, [source], tmp_path / "out")
    assert (tmp_path / "out" / "COMPLETE").exists()


def test_content_and_appearance_objects_shared_with_excluded_annotation_stay(tmp_path):
    with blank(2) as pdf:
        text = pdf.make_indirect(String("SharedKeptContent74"))
        appearance = pdf.make_stream(
            b"q 1 0 0 1 0 0 cm Q", Type=Name.XObject, Subtype=Name.Form, BBox=Array([0, 0, 5, 5])
        )
        annotation(pdf, 1, Contents=text, AP=Dictionary(N=appearance))
        annotation(pdf, 2, Contents=text, AP=Dictionary(N=appearance))
        source = save(pdf, tmp_path / "source.pdf")
    apply_plan(create_plan(source, order=(1,), exclusions=((2, "gone"),)), source, tmp_path / "out")
    with pikepdf.open(tmp_path / "out" / "result.pdf") as pdf:
        kept = pdf.pages[0].Annots[0]
        assert str(kept.Contents) == "SharedKeptContent74"
        assert kept.AP.N.read_bytes() == b"q 1 0 0 1 0 0 cm Q"


@pytest.mark.parametrize("kind", ["reply", "orphan", "link", "article"])
def test_rotate_only_does_not_reject_cross_page_replies(tmp_path, kind):
    source = fixture(tmp_path / "source.pdf", kind)
    plan = create_plan(source, rotations=((1, 90),))
    assert plan.schema_version == "plan/1"
    apply_plan(plan, source, tmp_path / "out")
    assert (tmp_path / "out" / "COMPLETE").exists()
