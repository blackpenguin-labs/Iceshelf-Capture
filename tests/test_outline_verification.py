"""Parent outline policy uses bounded worker evidence, not native PDF objects."""

import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from iceshelf_capture.errors import IsolationError
from iceshelf_capture.feature_status import report_evidence
from iceshelf_capture.feature_verification import (
    check_published_report,
    check_transform,
    expected_links,
    make_report,
    removals_for_output,
    verify_output,
)
from iceshelf_capture.models import Inventory, SourceDocument
from iceshelf_capture.models_features import (
    CatalogEntries,
    DocumentFeatures,
    DocumentFeaturesV4,
    FeatureRemovalV1,
    FeatureReportV1,
)
from iceshelf_capture.models_outline import OutlineEntry, outline_digest
from iceshelf_capture.models_worker_features import PageGeometry
from iceshelf_capture.publication import canonical_json, sha256
from iceshelf_capture.resume import Run
from iceshelf_capture.worker_protocol import EngineVersions, InventoryResult, TransformResult

BOX = (0.0, 0.0, 100.0, 200.0)
GEOMETRY = PageGeometry(
    media_box=BOX, crop_box=BOX, bleed_box=BOX, trim_box=BOX, art_box=BOX, user_unit=1.0
)
VERSIONS = EngineVersions(pikepdf="synthetic", qpdf="synthetic")
DIGEST = "a" * 64


def entry(title, target=None, *, depth=0, open=False, view=None, action=False):
    return OutlineEntry(
        title=title,
        target=target,
        depth=depth,
        open=open,
        view=(() if target is None else ("/Fit",)) if view is None else view,
        action=action,
    )


CHAPTERS = (entry("A", 1, open=True), entry("A.1", 2, depth=1), entry("B", 3))


def evidence(outline=CHAPTERS, *, count=3, **features):
    source = SourceDocument(sha256="b" * 64, size_bytes=100, page_count=count)
    return InventoryResult(
        inventory=Inventory(source=source, pages=()),
        page_digests=("c" * 64,) * count,
        engine_versions=VERSIONS,
        features=DocumentFeaturesV4(
            catalog=CatalogEntries(kinds=(), unknown_entries=0),
            source=source,
            outlines=outline is None or bool(outline),
            **features,
        ),
        geometry=(GEOMETRY,) * count,
        page_links=((),) * count,
        annotation_references=((),) * count,
        annotation_strays=False,
        outline=outline,
        outline_digest=outline_digest(outline),
        form_strays=False,
    )


def checked_evidence(outline=CHAPTERS, **kwargs):
    # Fresh verification workers return the digest, never the full title-bearing outline.
    return evidence(outline, **kwargs).model_copy(update={"outline": ()})


def report_for(inputs, outputs, *, rewrite_only=False):
    report = make_report(DIGEST, inputs, outputs, rewrite_only=rewrite_only)
    assert report.schema_version == "feature-report/5"
    assert "title" not in report.model_dump_json()
    return report


def removals(report):
    return [(r.output_file, r.input_index, r.feature) for r in report.removed]


def test_reorder_keeps_all_entries_without_outline_removal():
    source = evidence()
    mapping = ((0, 3), (0, 2), (0, 1))
    expected = (entry("A", 3, open=True), entry("A.1", 2, depth=1), entry("B", 1))
    report = report_for([source], [("result.pdf", mapping)])
    assert not report.removed
    verify_output(checked_evidence(expected), [source], mapping, rewrite_only=False)


def test_exclude_keeps_title_only_parent_and_reports_partial_loss():
    source = evidence()
    mapping = ((0, 2), (0, 3))
    expected = (entry("A", open=True), entry("A.1", 1, depth=1), entry("B", 2))
    report = report_for([source], [("result.pdf", mapping)])
    assert removals(report) == [("result.pdf", 0, "outline_items")]
    verify_output(checked_evidence(expected, count=2), [source], mapping, rewrite_only=False)


def test_all_outline_targets_excluded_leaves_no_outline():
    source = evidence((entry("Excluded", 1),))
    mapping = ((0, 2), (0, 3))
    report = report_for([source], [("result.pdf", mapping)])
    assert removals(report) == [("result.pdf", 0, "outline_items")]
    verify_output(checked_evidence((), count=2), [source], mapping, rewrite_only=False)


def test_split_reports_and_verifies_each_output():
    source = evidence()
    outputs = [("result-1.pdf", ((0, 1), (0, 2))), ("result-2.pdf", ((0, 3),))]
    report = report_for([source], outputs)
    assert removals(report) == [
        ("result-1.pdf", 0, "outline_items"),
        ("result-2.pdf", 0, "outline_items"),
    ]
    verify_output(
        checked_evidence(CHAPTERS[:2], count=2), [source], outputs[0][1], rewrite_only=False
    )
    verify_output(
        checked_evidence((entry("B", 1),), count=1), [source], outputs[1][1], rewrite_only=False
    )


def test_merge_appends_in_first_appearance_order():
    inputs = [evidence(), evidence((entry("Z", 1),), count=1)]
    mapping = ((1, 1), (0, 3), (0, 1), (0, 2))
    expected = (entry("Z", 1), entry("A", 3, open=True), entry("A.1", 4, depth=1), entry("B", 2))
    assert not report_for(inputs, [("result-1.pdf", mapping)]).removed
    verify_output(checked_evidence(expected, count=4), inputs, mapping, rewrite_only=False)


def test_unreadable_outline_is_removed_whole_not_as_items():
    source = evidence(None)
    source = source.model_copy(
        update={"features": source.features.model_copy(update={"outlines": True})}
    )
    mapping = ((0, 1), (0, 2), (0, 3))
    report = report_for([source], [("result.pdf", mapping)])
    assert removals(report) == [("result.pdf", 0, "outlines")]
    verify_output(checked_evidence(()), [source], mapping, rewrite_only=False)


@pytest.mark.parametrize("rewrite_only", [False, True])
@pytest.mark.parametrize(
    "change",
    ["title", "target", "depth", "open", "action", "view", "missing", "flag", "unreadable"],
)
def test_checked_outline_digest_must_match_exactly(change, rewrite_only):
    source = evidence()
    checked = checked_evidence()
    if change in ("title", "target", "depth", "open", "action", "view"):
        index = 1 if change == "depth" else 0
        value = {
            "title": "wrong",
            "target": 2,
            "depth": 0,
            "open": False,
            "action": True,
            "view": ("/XYZ", "10", None, "0"),
        }[change]
        entries = list(CHAPTERS)
        entries[index] = entries[index].model_copy(update={change: value})
        checked = checked_evidence(tuple(entries))
    elif change == "missing":
        checked = checked_evidence(())
    elif change == "unreadable":
        checked = checked_evidence(None)
    else:
        checked = checked.model_copy(
            update={"features": source.features.model_copy(update={"outlines": False})}
        )
    with pytest.raises(IsolationError, match="OUTPUT_INVALID"):
        verify_output(checked, [source], ((0, 1), (0, 2), (0, 3)), rewrite_only=rewrite_only)


@pytest.mark.parametrize("rewrite_only", [False, True])
@pytest.mark.parametrize("change", ["digest", "flag", "empty", "unreadable_flag"])
def test_inconsistent_source_outline_evidence_is_protocol_error(change, rewrite_only):
    source = evidence()
    if change == "digest":
        source = source.model_copy(update={"outline_digest": outline_digest(())})
    elif change == "flag":
        source = source.model_copy(
            update={"features": source.features.model_copy(update={"outlines": False})}
        )
    elif change == "empty":
        source = evidence(()).model_copy(
            update={"features": source.features.model_copy(update={"outlines": True})}
        )
    else:
        source = evidence(None).model_copy(
            update={"features": source.features.model_copy(update={"outlines": False})}
        )
    mapping = ((0, 1), (0, 2), (0, 3))
    with pytest.raises(IsolationError, match="WORKER_PROTOCOL"):
        removals_for_output([source], mapping, "result.pdf", rewrite_only=rewrite_only)
    with pytest.raises(IsolationError, match="WORKER_PROTOCOL"):
        report_for([source], [("result.pdf", mapping)], rewrite_only=rewrite_only)
    with pytest.raises(IsolationError, match="WORKER_PROTOCOL"):
        verify_output(checked_evidence(), [source], mapping, rewrite_only=rewrite_only)
    # Report construction validates inputs even when there are no output mappings.
    with pytest.raises(IsolationError, match="WORKER_PROTOCOL"):
        report_for([source], [], rewrite_only=rewrite_only)


def test_stripped_action_on_kept_entry_reports_outline_items():
    source = evidence((entry("A", 1, action=True),), count=1)
    mapping = ((0, 1),)
    report = report_for([source], [("result.pdf", mapping)])
    assert removals(report) == [("result.pdf", 0, "outline_items")]
    verify_output(
        checked_evidence((entry("A", 1),), count=1), [source], mapping, rewrite_only=False
    )


def test_merge_above_outline_bound_expects_absent_outline_and_loss_for_each_input():
    many = tuple(entry(str(k), 1) for k in range(600))
    inputs = [evidence(many, count=1), evidence(many, count=1)]
    mapping = ((0, 1), (1, 1))
    report = report_for(inputs, [("result.pdf", mapping)])
    assert removals(report) == [
        ("result.pdf", 0, "outline_items"),
        ("result.pdf", 1, "outline_items"),
    ]
    checked = checked_evidence((), count=2)
    assert not checked.features.outlines and checked.outline_digest == outline_digest(())
    verify_output(checked, inputs, mapping, rewrite_only=False)
    with pytest.raises(IsolationError, match="OUTPUT_INVALID"):
        verify_output(checked_evidence(many, count=2), inputs, mapping, rewrite_only=False)


def test_transform_requires_child_partial_outline_removal():
    inputs = [evidence()]
    outputs = [("result.pdf", ((0, 2),))]
    report = report_for(inputs, outputs)
    check_transform(
        TransformResult(engine_versions=VERSIONS, removed=report.removed),
        report,
        inputs,
        outputs,
        rewrite_only=False,
    )
    with pytest.raises(IsolationError, match="OUTPUT_INVALID"):
        check_transform(
            TransformResult(engine_versions=VERSIONS), report, inputs, outputs, rewrite_only=False
        )


@pytest.mark.parametrize("outline", [CHAPTERS, None])
def test_rewrite_requires_unchanged_outline(outline):
    source = evidence(outline)
    mapping = ((0, 1), (0, 2), (0, 3))
    assert not report_for([source], [("result.pdf", mapping)], rewrite_only=True).removed
    checked = checked_evidence(outline)
    verify_output(checked, [source], mapping, rewrite_only=True)
    changed = checked.model_copy(update={"outline_digest": outline_digest(())})
    with pytest.raises(IsolationError, match="OUTPUT_INVALID"):
        verify_output(changed, [source], mapping, rewrite_only=True)


def test_resolved_named_link_targets_remap_like_explicit_links():
    source = evidence((), named_destinations=True, named_destination_link_pages=(1,))
    source = source.model_copy(update={"page_links": (((2,), (3,)), (), ())})
    mapping = ((0, 2), (0, 1), (0, 1))
    links, dead = expected_links([source], mapping, rewrite_only=False)
    assert links == ((), ((1,),), ((1,),))
    assert dead == {0: {2, 3}}
    report = report_for([source], [("result.pdf", mapping)])
    assert removals(report) == [
        ("result.pdf", 0, "named_destinations"),
        ("result.pdf", 0, "dead_links"),
    ]
    checked = checked_evidence(()).model_copy(update={"page_links": links})
    verify_output(checked, [source], mapping, rewrite_only=False)
    checked = checked.model_copy(
        update={
            "features": checked.features.model_copy(update={"named_destination_link_pages": (2,)})
        }
    )
    with pytest.raises(IsolationError, match="OUTPUT_INVALID"):
        verify_output(checked, [source], mapping, rewrite_only=False)


def test_removal_order_is_stable_and_unused_inputs_are_not_reported():
    inputs = [evidence(None, metadata=True, named_destinations=True), evidence()]
    inputs[0] = inputs[0].model_copy(
        update={"features": inputs[0].features.model_copy(update={"outlines": True})}
    )
    report = report_for(inputs, [("result.pdf", ((1, 2), (0, 1)))])
    assert removals(report) == [
        ("result.pdf", 0, "outlines"),
        ("result.pdf", 0, "named_destinations"),
        ("result.pdf", 0, "metadata"),
        ("result.pdf", 1, "outline_items"),
    ]
    assert not report_for(inputs, [("result.pdf", ((1, 1), (1, 2), (1, 3)))]).removed


@pytest.mark.parametrize("version", [1, 2, 3, 4])
def test_status_reads_stored_report(tmp_path, version):
    source = DocumentFeatures(source=evidence().features.source, outlines=True)
    old = FeatureReportV1(
        plan_digest=DIGEST,
        inputs=(source,),
        removed=(FeatureRemovalV1(feature="outlines", input_index=0, output_file="result.pdf"),),
    )
    value = old.model_dump(mode="json")
    if version >= 2:
        value["schema_version"] = f"feature-report/{version}"
        value["removed"][0]["feature"] = "outline_items"
    data = canonical_json(value) + b"\n"
    (tmp_path / "features.json").write_bytes(data)
    journal = SimpleNamespace(started=SimpleNamespace(artifacts=("features.json",)))
    plan = SimpleNamespace(schema_version="plan/2", plan_digest=DIGEST, source=source.source)
    assert report_evidence(tmp_path, plan, journal, {"result.pdf"}) == {
        "features.json": sha256(data)
    }
    value = old.model_dump(mode="json")
    value["removed"][0]["feature"] = "outline_items"
    with pytest.raises(ValidationError):
        FeatureReportV1.model_validate_json(json.dumps(value))


def test_resume_fails_closed_on_published_v1_report_without_changes(tmp_path):
    inputs = [evidence(())]
    report = report_for(inputs, [("result.pdf", ((0, 1), (0, 2), (0, 3)))])
    old = FeatureReportV1(
        plan_digest=DIGEST, inputs=(DocumentFeatures(source=report.inputs[0].source),), removed=()
    )
    data = canonical_json(old.model_dump(mode="json")) + b"\n"
    path = tmp_path / "features.json"
    path.write_bytes(data)
    run = Run(tmp_path, None, None)
    run.published["features.json"] = SimpleNamespace(sha256=sha256(data))
    inode = path.stat().st_ino
    with pytest.raises(IsolationError, match="OUTPUT_INVALID"):
        check_published_report(run, report)
    assert path.read_bytes() == data and path.stat().st_ino == inode
