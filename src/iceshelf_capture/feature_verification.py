"""Parent-only feature/geometry policy verification and deterministic warning reports."""

from typing import get_args

from iceshelf_capture.annotation_planning import plan_annotations, require_annotation_evidence
from iceshelf_capture.errors import IsolationError, output_invalid
from iceshelf_capture.form_planning import plan_form
from iceshelf_capture.models_features import (
    CatalogLoss,
    FeatureRemoval,
    FeatureReportV5,
    RemovalFeature,
)
from iceshelf_capture.models_form import form_digest
from iceshelf_capture.models_optional_content import optional_digest
from iceshelf_capture.models_outline import outline_digest
from iceshelf_capture.optional_content_planning import plan_optional_content
from iceshelf_capture.outline_planning import plan_outline
from iceshelf_capture.publication import canonical_json
from iceshelf_capture.worker_protocol import TransformResult

# Form removals come from the form planner (#19b.3), not from document-level feature flags.
DOCUMENT_REMOVALS = tuple(
    feature
    for feature in get_args(RemovalFeature)
    if feature not in ("dead_links", "form_actions", "form_fields")
)
REJECTED = ("signatures", "xfa", "portfolio")


def _complete_evidence(result) -> bool:
    count = result.inventory.source.page_count
    return not (
        result.features is None
        or result.features.source != result.inventory.source
        or len(result.geometry) != count
        or len(result.page_links) != count
    )


def _require_source_evidence(inputs):
    for result in inputs:
        if not _complete_evidence(result):
            raise IsolationError("WORKER_PROTOCOL")
        require_annotation_evidence(result)
        layers = result.optional_content
        if (
            result.optional_content_digest != optional_digest(layers)
            or (
                layers is not None
                and layers.groups
                and len(layers.pages) != result.inventory.source.page_count
            )
            or (layers is None) != (result.features.optional_content_problem is not None)
            or (layers is not None and bool(layers.groups) and not result.features.optional_content)
        ):
            raise IsolationError("WORKER_PROTOCOL")
        if (
            result.form_digest != form_digest(result.form)
            or (result.form is None) != (result.features.form_problem is not None)
            or (result.form is not None and bool(result.form.fields) != result.features.acroform)
        ):
            raise IsolationError("WORKER_PROTOCOL")
        if result.outline_digest != outline_digest(result.outline) or result.features.outlines != (
            result.outline is None or bool(result.outline)
        ):
            raise IsolationError("WORKER_PROTOCOL")


def expected_links(inputs, mapping, *, rewrite_only):
    targets = {}
    for page, key in enumerate(mapping, 1):
        targets.setdefault(key, page)
    links, removed = [], {}
    for page, (i, n) in enumerate(mapping, 1):
        kept = []
        for group in inputs[i].page_links[n - 1]:
            if not rewrite_only and any((i, target) not in targets for target in group):
                removed.setdefault(i, set()).add(page)
            else:
                kept.append(
                    group if rewrite_only else tuple(targets[i, target] for target in group)
                )
        links.append(tuple(kept))
    return tuple(links), removed


def removals_for_output(inputs, mapping, output_file, *, rewrite_only, deskewed=frozenset()):
    _require_source_evidence(inputs)
    forms = None
    if not rewrite_only:
        plan_annotations(inputs, mapping, output_file)
        plan_optional_content([r.optional_content for r in inputs], mapping)
        forms = plan_form(
            [r.form for r in inputs], mapping, deskewed, [r.page_links for r in inputs]
        )
    _, dead = expected_links(inputs, mapping, rewrite_only=rewrite_only)
    lost = plan_outline([r.outline for r in inputs], mapping).lost if not rewrite_only else ()
    removed = []
    for i in sorted({i for i, _ in mapping}):
        source = inputs[i]
        for feature in DOCUMENT_REMOVALS:
            if feature == "outline_items":
                present = i in lost
            elif feature == "outlines":
                present = source.features.outlines and source.outline is None
            else:
                present = getattr(source.features, feature)
            if feature == "structure_tree":
                present |= any(
                    n in source.features.struct_parent_pages for j, n in mapping if j == i
                )
            if rewrite_only:
                present = source.features.pdfa_claim and (
                    feature == "pdfa_claim" or (feature == "metadata" and not source.has_info)
                )
            if present:
                removed.append(
                    FeatureRemoval(feature=feature, input_index=i, output_file=output_file)
                )
        if i in dead:
            removed.append(
                FeatureRemoval(
                    feature="dead_links",
                    input_index=i,
                    output_file=output_file,
                    output_pages=tuple(sorted(dead[i])),
                )
            )
        if forms is not None:
            removed.extend(
                FeatureRemoval(feature=feature, input_index=i, output_file=output_file)
                for feature, indices in (
                    ("form_actions", forms.form_actions),
                    ("form_fields", forms.form_fields),
                )
                if i in indices
            )
    return tuple(removed)


def make_report(plan_digest, inputs, outputs, *, rewrite_only):
    """outputs contains (actual output file name, ordered (input index, page) mapping), plus
    optionally the set of deskewed (input index, page) pairs."""
    _require_source_evidence(inputs)
    return FeatureReportV5(
        plan_digest=plan_digest,
        inputs=tuple(r.features for r in inputs),
        catalog_losses=tuple(
            CatalogLoss(
                input_index=i,
                output_file=name,
                kinds=catalog.kinds,
                unknown_entries=catalog.unknown_entries,
            )
            for name, mapping, *_ in outputs
            if not rewrite_only
            for i in sorted({index for index, _ in mapping})
            if (catalog := inputs[i].features.catalog).kinds or catalog.unknown_entries
        ),
        removed=tuple(
            r
            for name, mapping, *deskewed in outputs
            for r in removals_for_output(
                inputs,
                mapping,
                name,
                rewrite_only=rewrite_only,
                deskewed=deskewed[0] if deskewed else frozenset(),
            )
        ),
    )


def verify_output(checked, inputs, mapping, *, rewrite_only, deskewed=frozenset()):
    _require_source_evidence(inputs)
    if not _complete_evidence(checked):
        raise output_invalid("feature_evidence")
    expected_geometry = tuple(inputs[i].geometry[n - 1] for i, n in mapping)
    if checked.geometry != expected_geometry:
        raise output_invalid("page_geometry")
    expected, _ = expected_links(inputs, mapping, rewrite_only=rewrite_only)
    if checked.page_links != expected:
        raise output_invalid("page_links")
    features = checked.features
    if rewrite_only:
        source = inputs[0]
        expected = source.features.model_dump(exclude={"source"})
        if source.features.pdfa_claim:
            expected.update(pdfa_claim=False, metadata=source.has_info)
        # plan/1 rotates pages in place and never touches the outline. An unreadable source
        # outline (digest None) can only be matched by an equally unreadable one; that is the
        # pre-#19b.1 guarantee (feature flags only), not proof of an identical outline.
        if (
            (source.features.catalog.kinds and source.catalog_settings_digest is None)
            or checked.catalog_settings_digest != source.catalog_settings_digest
            or checked.optional_content_digest != source.optional_content_digest
            or checked.form_digest != source.form_digest
            or checked.outline_digest != outline_digest(source.outline)
            or features.model_dump(exclude={"source"}) != expected
        ):
            raise output_invalid("document_features")
    else:
        entries = plan_outline([r.outline for r in inputs], mapping).entries
        layers = plan_optional_content([r.optional_content for r in inputs], mapping).evidence
        form = plan_form(
            [r.form for r in inputs], mapping, deskewed, [r.page_links for r in inputs]
        ).evidence
        if checked.form_strays is not False or checked.annotation_strays is not False:
            raise output_invalid("stray_objects")
        absent = (
            *REJECTED,
            *(n for n in DOCUMENT_REMOVALS if n not in ("outlines", "outline_items")),
        )
        if (
            checked.form_digest != form_digest(form)
            or features.acroform != bool(form.fields)
            or features.form_problem is not None
            or checked.optional_content_digest != optional_digest(layers)
            or features.optional_content != bool(layers.groups)
            or features.optional_content_problem is not None
            or checked.outline_digest != outline_digest(entries)
            or features.outlines != bool(entries)
            or any(getattr(features, name) for name in absent)
            or features.catalog.kinds
            or features.catalog.unknown_entries
            or features.dead_link_pages
            or features.struct_parent_pages
            or features.named_destination_link_pages
        ):
            raise output_invalid("document_features")


def check_transform(result, report, inputs, outputs, *, rewrite_only):
    """The transform's local removals must agree with source/mapping evidence."""
    if not isinstance(result, TransformResult):
        raise IsolationError("WORKER_PROTOCOL")
    local_tags = {
        (file_name, i)
        for file_name, mapping in outputs
        for i, n in mapping
        if n in inputs[i].features.struct_parent_pages
    }
    expected = tuple(
        r
        for r in report.removed
        if rewrite_only
        or r.feature in ("dead_links", "outline_items", "form_actions", "form_fields")
        or (r.feature == "structure_tree" and (r.output_file, r.input_index) in local_tags)
    )
    if result.engine_versions != inputs[0].engine_versions:
        raise IsolationError("WORKER_PROTOCOL")

    def key(r):
        return r.output_file, r.input_index, r.feature

    if sorted(result.removed, key=key) != sorted(expected, key=key):
        raise output_invalid("feature_removals")


def check_published_report(run, report):
    data = run.data("features.json")
    if data is not None and data != canonical_json(report.model_dump(mode="json")) + b"\n":
        raise output_invalid("feature_report")
