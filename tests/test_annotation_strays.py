"""Whole-file annotation invariant and fail-closed worker evidence tests."""

import pikepdf
import pytest
from pikepdf import Array, Dictionary, Name

from iceshelf_capture import limits
from iceshelf_capture.errors import IsolationError
from iceshelf_capture.execution import apply_plan
from iceshelf_capture.feature_verification import _require_source_evidence, verify_output
from iceshelf_capture.models_annotation import AnnotationReference
from iceshelf_capture.native_annotation_strays import ANNOTATION_SUBTYPES, annotation_strays
from iceshelf_capture.planning import create_plan
from iceshelf_capture.worker_protocol import InventoryResult, WorkerSuccess
from iceshelf_capture.worker_runner import inventory_snapshot_result
from tests.form_helpers import blank, save
from tests.test_annotation_references import annotation, fixture
from tests.test_form_leaks import with_unreachable_object


def test_stray_reply_annotation_is_found(tmp_path):
    source = fixture(tmp_path / "reply.pdf", "orphan")
    with pikepdf.open(source) as pdf:
        assert annotation_strays(pdf) is True


def test_unreachable_annotation_is_found(tmp_path):
    with blank(1) as pdf:
        source = save(pdf, tmp_path / "source.pdf")
    path = with_unreachable_object(
        source,
        b"<< /Type /Annot /Subtype /Text /Rect [0 0 1 1] /Contents (secret) >>",
        tmp_path / "stray.pdf",
    )
    with pikepdf.open(path) as pdf:
        assert annotation_strays(pdf) is True
    checked = inventory_snapshot_result(
        path.read_bytes(), mode=limits.DEFAULT_MODE, operation="verify"
    )
    assert checked.annotation_strays is True


def test_direct_annotation_membership_and_non_annotation_subtypes(tmp_path):
    with blank(1) as pdf:
        pdf.pages[0].obj.Annots = Array(
            [Dictionary(Type=Name.Annot, Subtype=Name.Text, Rect=Array([0, 0, 1, 1]))]
        )
        pdf.Root.Artifact = Dictionary(Subtype=Name.Watermark)
        pdf.Root.Instance = Dictionary(Subtype=Name("/3D"))
        pdf.Root.Sound = Dictionary(Subtype=Name.Sound)
        source = save(pdf, tmp_path / "direct.pdf")
    with pikepdf.open(source) as pdf:
        assert pdf.pages[0].Annots[0].objgen == (0, 0)
        assert annotation_strays(pdf) is False


@pytest.mark.parametrize("subtype", sorted(ANNOTATION_SUBTYPES))
@pytest.mark.parametrize("marker", ["type", "rect"])
def test_annotation_candidate_requires_subtype_and_marker(subtype, marker):
    with blank(1) as pdf:
        entries = {"Subtype": Name(subtype)}
        if marker == "type":
            entries["Type"] = Name.Annot
        else:
            entries["Rect"] = Array([0, 0, 1, 1])
        pdf.Root.Stray = pdf.make_indirect(Dictionary(**entries))
        assert annotation_strays(pdf) is True


def test_shared_array_with_direct_annotation_membership(tmp_path):
    with blank(2) as pdf:
        annots = pdf.make_indirect(
            Array([Dictionary(Type=Name.Annot, Subtype=Name.Text, Rect=Array([0, 0, 1, 1]))])
        )
        for page in pdf.pages:
            page.obj.Annots = annots
        source = save(pdf, tmp_path / "shared.pdf")
    with pikepdf.open(source) as pdf:
        assert annotation_strays(pdf) is False


def test_article_bead_pointing_outside_page_tree_is_stray(tmp_path):
    source = fixture(tmp_path / "source.pdf", "article")
    with pikepdf.open(source) as pdf:
        pdf.pages[0].B[0].P = pdf.make_indirect(Dictionary(Type=Name.Page))
        assert annotation_strays(pdf) is True


def test_shared_indirect_annotation_membership(tmp_path):
    with blank(2) as pdf:
        annot = annotation(pdf, 1)
        pdf.pages[1].obj.Annots = Array([annot])
        source = save(pdf, tmp_path / "shared.pdf")
    with pikepdf.open(source) as pdf:
        assert annotation_strays(pdf) is False


@pytest.fixture
def composed(tmp_path):
    source = fixture(tmp_path / "source.pdf")
    original = inventory_snapshot_result(source.read_bytes(), mode=limits.DEFAULT_MODE)
    apply_plan(create_plan(source, order=(2, 1)), source, tmp_path / "out")
    checked = inventory_snapshot_result(
        (tmp_path / "out" / "result.pdf").read_bytes(), mode=limits.DEFAULT_MODE, operation="verify"
    )
    return original, checked


@pytest.mark.parametrize("flag", [None, True, "missing"])
def test_verification_requires_explicit_false(composed, flag):
    original, checked = composed
    verify_output(checked, [original], ((0, 2), (0, 1)), rewrite_only=False)
    if flag == "missing":
        changed = InventoryResult.model_validate(checked.model_dump(exclude={"annotation_strays"}))
    else:
        changed = checked.model_copy(update={"annotation_strays": flag})
    with pytest.raises(IsolationError, match="OUTPUT_INVALID"):
        verify_output(changed, [original], ((0, 2), (0, 1)), rewrite_only=False)


@pytest.mark.parametrize(
    "evidence",
    [
        None,
        (),
        ((),),
        ((), (), ()),
        ((AnnotationReference(kind="reply", pages=(3,)),), ()),
    ],
)
def test_missing_or_wrong_length_source_evidence_is_protocol_error(composed, evidence):
    original, _ = composed
    changed = original.model_copy(update={"annotation_references": evidence})
    with pytest.raises(IsolationError, match="WORKER_PROTOCOL"):
        _require_source_evidence([changed])


@pytest.mark.parametrize("evidence", [None, (), ((),), "missing"])
def test_worker_runner_requires_source_evidence(tmp_path, monkeypatch, evidence):
    from iceshelf_capture import worker_runner

    source = fixture(tmp_path / "source.pdf")
    data = source.read_bytes()
    original = inventory_snapshot_result(data, mode=limits.DEFAULT_MODE)
    fields = original.model_dump(exclude={"inventory", "annotation_references"})
    if evidence != "missing":
        fields["annotation_references"] = evidence
    response = WorkerSuccess(result=original.inventory, **fields)
    monkeypatch.setattr(worker_runner, "run_worker", lambda *args, **kwargs: response)
    with pytest.raises(IsolationError, match="WORKER_PROTOCOL"):
        inventory_snapshot_result(data, mode=limits.DEFAULT_MODE)


@pytest.mark.parametrize("omit", [False, True])
def test_verification_worker_missing_or_null_flag_fails_closed(
    composed, tmp_path, monkeypatch, omit
):
    from iceshelf_capture import worker_runner

    original, checked = composed
    fields = checked.model_dump(exclude={"inventory", "annotation_strays"})
    if not omit:
        fields["annotation_strays"] = None
    response = WorkerSuccess(result=checked.inventory, **fields)
    monkeypatch.setattr(worker_runner, "run_worker", lambda *args, **kwargs: response)
    result = inventory_snapshot_result(
        (tmp_path / "out" / "result.pdf").read_bytes(), mode=limits.DEFAULT_MODE, operation="verify"
    )
    with pytest.raises(IsolationError, match="OUTPUT_INVALID"):
        verify_output(result, [original], ((0, 2), (0, 1)), rewrite_only=False)


def test_article_walk_bound_is_unknown_and_source_is_unsupported(tmp_path, monkeypatch):
    from iceshelf_capture import native_annotation_references

    source = fixture(tmp_path / "source.pdf", "article")
    with pikepdf.open(source) as pdf:
        monkeypatch.setattr(native_annotation_references, "MAX_NODES", 1)
        assert annotation_strays(pdf) is None
        refs = native_annotation_references.annotation_references(pdf)
        assert all(any(ref.unsupported for ref in page) for page in refs)


def test_invariant_bound_is_unknown(monkeypatch):
    from iceshelf_capture import native_annotation_strays

    with blank(1) as pdf:
        monkeypatch.setattr(native_annotation_strays, "MAX_NODES", 1)
        assert annotation_strays(pdf) is None


def test_issue_74_composition_without_the_planner_gate_is_caught(tmp_path):
    # The #74 repro at the writer: without the plan-time gate the reply target is copied.
    from iceshelf_capture.native_feature_cleanup import compose_pages
    from tests.test_annotation_references import SECRET

    source = fixture(tmp_path / "source.pdf")
    with pikepdf.open(source) as pdf, pikepdf.Pdf.new() as derivative:
        compose_pages(derivative, [pdf], ((0, 1, 0),), "result.pdf")
        output = save(derivative, tmp_path / "result.pdf")
    assert SECRET.encode() in output.read_bytes()
    with pikepdf.open(output) as pdf:
        assert annotation_strays(pdf) is True
