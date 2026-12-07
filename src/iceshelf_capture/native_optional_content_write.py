"""Rebuild the output catalog using the pure optional-content projection."""

import json
from decimal import Decimal

import pikepdf

from iceshelf_capture.native_optional_content import catalog_groups, optional_content
from iceshelf_capture.optional_content_planning import plan_optional_content


def _pdf_value(value, groups):
    if isinstance(value, list):
        return pikepdf.Array([_pdf_value(v, groups) for v in value])
    if isinstance(value, dict):
        if set(value) == {"group"}:
            return groups[value["group"]]
        if set(value) == {"name"}:
            return pikepdf.Name(value["name"])
        if set(value) == {"text"}:
            return pikepdf.String(value["text"])
        if set(value) == {"number"}:
            return Decimal(value["number"])
        return pikepdf.Dictionary({k: _pdf_value(v, groups) for k, v in value.items()})
    return value


def write_optional_content(derivative, pdfs, mapping):
    """copy_foreign shares the page-copy cache, preserving group reference identities."""
    used = {i for i, _ in mapping}
    sources = [optional_content(pdf) if i in used else None for i, pdf in enumerate(pdfs)]
    plan = plan_optional_content(sources, mapping)
    if not plan.origins:
        return
    catalogs = {i: catalog_groups(pdfs[i])[0] for i in used if sources[i].groups}
    groups = [derivative.copy_foreign(catalogs[i][k]) for i, k in plan.origins]
    config = plan.evidence.config
    default = pikepdf.Dictionary(
        BaseState=pikepdf.Name.ON,
        OFF=pikepdf.Array(
            [g for g, e in zip(groups, plan.evidence.groups, strict=True) if not e.visible]
        ),
    )
    for field, key in (
        ("order", "/Order"),
        ("radio", "/RBGroups"),
        ("locked", "/Locked"),
        ("automatic", "/AS"),
        ("intent", "/Intent"),
        ("list_mode", "/ListMode"),
    ):
        default[key] = _pdf_value(json.loads(getattr(config, field)), groups)
    derivative.Root.OCProperties = pikepdf.Dictionary(OCGs=pikepdf.Array(groups), D=default)
