"""Pure optional-content projection shared by writing child and verifying parent."""

import json
from typing import NamedTuple

from iceshelf_capture.errors import CaptureError
from iceshelf_capture.models_optional_content import (
    OptionalConfig,
    OptionalContent,
    OptionalPage,
    OptionalSite,
)
from iceshelf_capture.publication import canonical_json


def encoded(value):
    return canonical_json(value).decode("utf-8")


def project(value, indices):
    """Filter tagged structures, preserving nesting but not empty label-only branches."""
    if isinstance(value, dict):
        if set(value) == {"group"}:
            index = indices.get(value["group"])
            return None if index is None else {"group": index}
        result = {k: project(v, indices) for k, v in value.items()}
        return {k: v for k, v in result.items() if v is not None or value[k] is None}
    if isinstance(value, list):
        result = [item for v in value if (item := project(v, indices)) is not None and item != []]
        if not any(not isinstance(v, dict) or set(v) != {"text"} for v in result):
            return []
        return result
    return value


class PlannedOptionalContent(NamedTuple):
    evidence: OptionalContent
    origins: tuple[tuple[int, int], ...]


def _page(source, i, n, targets):
    page = source.pages[n - 1] if source.pages else OptionalPage()
    if page.static_groups is None:
        return page
    groups, memberships = set(page.static_groups), set(page.static_memberships)
    contributions = [(page.static_sites, page.static_memberships, ())]
    annotation_index = 0
    for link in page.links:
        if all((i, target) in targets for target in link.targets):
            groups.update(link.groups)
            memberships.update(link.memberships)
            contributions.append((link.sites, link.memberships, ("/Annots", str(annotation_index))))
            annotation_index += 1
    members = tuple(sorted(memberships))
    sites = []
    for references, original_members, prefix in contributions:
        for site in references:
            sites.append(
                site.model_copy(
                    update={
                        "path": (*prefix, *site.path),
                        "membership": members.index(original_members[site.membership])
                        if site.membership is not None
                        else None,
                    }
                )
            )
    return OptionalPage(
        groups=tuple(sorted(groups)),
        memberships=members,
        sites=tuple(sorted(sites, key=lambda site: site.path)),
    )


def plan_optional_content(inputs, mapping):
    """Keep reachable groups in input-first-appearance then source catalog order."""
    order = list(dict.fromkeys(i for i, _ in mapping))
    targets = set(mapping)
    groups, origins, configs, translations = [], [], [], {}
    combined = {key: [] for key in ("order", "radio", "locked", "automatic")}
    for i in order:
        source = inputs[i]
        if source is None:
            raise CaptureError(
                "Optional content is malformed or exceeds the supported bounds.",
                code="UNSUPPORTED_FEATURE",
            )
        kept = set()
        for j, n in mapping:
            if j == i and source.pages:
                kept.update(_page(source, i, n, targets).groups)
        indices = {}
        for k in sorted(kept):
            indices[k] = len(groups)
            groups.append(source.groups[k])
            origins.append((i, k))
        translations[i] = indices
        if not indices:
            continue
        if source.config is None:
            raise CaptureError(
                "Referenced optional-content groups have no default configuration.",
                code="UNSUPPORTED_FEATURE",
            )
        config = source.config
        if configs and config.intent != configs[0].intent:
            raise CaptureError(
                "Cannot merge optional content with different default Intent.",
                code="UNSUPPORTED_FEATURE",
            )
        if configs and config.list_mode != configs[0].list_mode:
            raise CaptureError(
                "Cannot merge optional content with different ListMode.", code="UNSUPPORTED_FEATURE"
            )
        configs.append(config)
        for key in combined:
            values = project(json.loads(getattr(config, key)), indices)
            if key == "automatic":
                values = [v for v in values if v.get("/OCGs")]
            combined[key].extend(values)
    pages = []
    for i, n in mapping:
        source = inputs[i]
        page = _page(source, i, n, targets)
        indices = translations[i]
        translated = [encoded(project(json.loads(v), indices)) for v in page.memberships]
        members = tuple(sorted(set(translated)))
        pages.append(
            OptionalPage(
                groups=tuple(sorted(indices[k] for k in page.groups)),
                memberships=members,
                sites=tuple(
                    OptionalSite(
                        path=site.path,
                        group=indices[site.group] if site.group is not None else None,
                        membership=members.index(translated[site.membership])
                        if site.membership is not None
                        else None,
                    )
                    for site in page.sites
                ),
            )
        )
    if len(groups) > 4096:
        raise CaptureError(
            "Optional content exceeds the supported group bound.", code="UNSUPPORTED_FEATURE"
        )
    config = None
    if configs:
        config = OptionalConfig(
            intent=configs[0].intent,
            list_mode=configs[0].list_mode,
            **{key: encoded(value) for key, value in combined.items()},
        )
    # Absent evidence is page-count independent, matching plain-PDF protocol defaults.
    evidence = OptionalContent(
        groups=tuple(groups), pages=tuple(pages) if groups else (), config=config
    )
    return PlannedOptionalContent(evidence, tuple(origins))
