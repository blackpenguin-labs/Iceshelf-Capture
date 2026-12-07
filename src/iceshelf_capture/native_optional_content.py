"""Bounded, read-only optional-content extraction inside the native worker."""

from decimal import Decimal

import pikepdf

from iceshelf_capture.models_optional_content import (
    OptionalConfig,
    OptionalContent,
    OptionalGroup,
    OptionalLink,
    OptionalPage,
    OptionalSite,
)
from iceshelf_capture.native_features import (
    MAX_GRAPH_DEPTH,
    MAX_GRAPH_NODES,
    _array,
    _dict,
    _TraversalLimit,
    _walk,
)
from iceshelf_capture.optional_content_planning import encoded
from iceshelf_capture.publication import sha256

# Leave ample room in the 8 MiB response for inventory, outlines, and JSON escaping.
MAX_OPTIONAL_CONTENT_BYTES = 1024 * 1024


class InvalidOptionalContent(ValueError):
    """Unknown, malformed, ambiguous, or out-of-budget layer semantics."""


def catalog_groups(pdf):
    props = pdf.Root.get("/OCProperties")
    if not isinstance(props, pikepdf.Dictionary):
        raise InvalidOptionalContent
    groups = props.get("/OCGs")
    if not isinstance(groups, pikepdf.Array) or len(groups) > MAX_GRAPH_NODES:
        raise InvalidOptionalContent
    indices, unique = {}, []
    for group in groups:
        if (
            not isinstance(group, pikepdf.Dictionary)
            or group.get("/Type") != pikepdf.Name.OCG
            or group.objgen == (0, 0)
        ):
            raise InvalidOptionalContent
        if group.objgen not in indices:
            indices[group.objgen] = len(unique)
            unique.append(group)
    return tuple(unique), indices


def serializer(indices):
    """Canonical tagged PDF values with a shared depth/node/byte budget per structure."""
    budget = MAX_GRAPH_NODES

    def convert(value, depth=0):
        nonlocal budget
        budget -= 1
        if budget < 0 or depth > MAX_GRAPH_DEPTH:
            raise InvalidOptionalContent
        if _dict(value).get("/Type") == pikepdf.Name.OCG:
            index = indices.get(value.objgen)
            if index is None:
                raise InvalidOptionalContent
            return {"group": index}
        if isinstance(value, pikepdf.Stream):
            raise InvalidOptionalContent
        if isinstance(value, pikepdf.Dictionary):
            if len(value) > MAX_GRAPH_NODES:
                raise InvalidOptionalContent
            return {k: convert(v, depth + 1) for k, v in value.items()}
        if isinstance(value, pikepdf.Array):
            if len(value) > MAX_GRAPH_NODES:
                raise InvalidOptionalContent
            return [convert(v, depth + 1) for v in value]
        if isinstance(value, pikepdf.Name):
            result = {"name": str(value)}
        elif isinstance(value, pikepdf.String):
            result = {"text": str(value)}
        elif isinstance(value, Decimal | float):
            result = {"number": str(value)}
        elif value is None or isinstance(value, bool | int):
            result = value
        else:
            raise InvalidOptionalContent
        if len(encoded(result)) > 8192:
            raise InvalidOptionalContent
        return result

    def serialize(value):
        result = convert(value)
        if len(encoded(result)) > 262144:
            raise InvalidOptionalContent
        return result

    return serialize


def _intent(value):
    values = value if isinstance(value, pikepdf.Array) else (value,)
    if not 1 <= len(values) <= 32 or any(not isinstance(v, pikepdf.Name) for v in values):
        raise InvalidOptionalContent
    return encoded([{"name": name} for name in sorted({str(v) for v in values})])


def _group_list(value, indices):
    if not isinstance(value, pikepdf.Array) or len(value) > MAX_GRAPH_NODES:
        raise InvalidOptionalContent
    result = set()
    for group in value:
        if not isinstance(group, pikepdf.Dictionary) or group.objgen not in indices:
            raise InvalidOptionalContent
        result.add(indices[group.objgen])
    return result


def _visibility_expression(value, indices, depth=0, budget=None):
    if budget is None:
        budget = [MAX_GRAPH_NODES]
    budget[0] -= 1
    if budget[0] < 0 or depth > MAX_GRAPH_DEPTH:
        raise InvalidOptionalContent
    if isinstance(value, pikepdf.Dictionary):
        if value.get("/Type") != pikepdf.Name.OCG or value.objgen not in indices:
            raise InvalidOptionalContent
        return
    if not isinstance(value, pikepdf.Array) or not 2 <= len(value) <= MAX_GRAPH_NODES:
        raise InvalidOptionalContent
    if value[0] not in (pikepdf.Name.And, pikepdf.Name.Or, pikepdf.Name.Not):
        raise InvalidOptionalContent
    if value[0] == pikepdf.Name.Not and len(value) != 2:
        raise InvalidOptionalContent
    for item in value[1:]:
        _visibility_expression(item, indices, depth + 1, budget)


def _references(seeds, indices):
    found, memberships, sites = set(), set(), []
    nodes, byte_count = 0, 0

    def visit(obj, path, ancestors=()):
        nonlocal nodes, byte_count
        nodes += 1
        byte_count += len(encoded(path).encode())
        if byte_count > MAX_OPTIONAL_CONTENT_BYTES:
            raise InvalidOptionalContent
        if nodes > MAX_GRAPH_NODES or len(path) > MAX_GRAPH_DEPTH:
            raise InvalidOptionalContent
        identity = getattr(obj, "objgen", (0, 0))
        if identity != (0, 0) and identity in ancestors:
            raise InvalidOptionalContent
        ancestors = (*ancestors, identity) if identity != (0, 0) else ancestors
        kind = _dict(obj).get("/Type")
        if kind == pikepdf.Name.OCG:
            if obj.objgen not in indices:
                raise InvalidOptionalContent
            found.add(indices[obj.objgen])
            sites.append((path, indices[obj.objgen], None))
            return
        elif kind == pikepdf.Name.OCMD:
            policy = obj.get("/P", pikepdf.Name.AnyOn)
            if policy not in (
                pikepdf.Name.AnyOn,
                pikepdf.Name.AllOn,
                pikepdf.Name.AnyOff,
                pikepdf.Name.AllOff,
            ):
                raise InvalidOptionalContent
            members = obj.get("/OCGs", pikepdf.Array())
            if isinstance(members, pikepdf.Dictionary):
                members = pikepdf.Array([members])
            member_indices = _group_list(members, indices)
            found.update(member_indices)
            ve = obj.get("/VE")
            if ve is not None:
                _visibility_expression(ve, indices)
            membership = encoded(
                {
                    "/P": {"name": str(policy)},
                    "/OCGs": [{"group": k} for k in sorted(member_indices)],
                    "/VE": serializer(indices)(ve),
                }
            )
            byte_count += len(encoded(membership).encode())
            if byte_count > MAX_OPTIONAL_CONTENT_BYTES:
                raise InvalidOptionalContent
            memberships.add(membership)
            sites.append((path, None, membership))
            # /VE groups contribute reachability, but are not independent reference sites.
            for item in _walk(ve, lambda v: v if isinstance(v, pikepdf.Array) else ()):
                if _dict(item).get("/Type") == pikepdf.Name.OCG:
                    found.add(indices[item.objgen])
            return
        if "/OC" in _dict(obj) and _dict(obj["/OC"]).get("/Type") not in (
            pikepdf.Name.OCG,
            pikepdf.Name.OCMD,
        ):
            raise InvalidOptionalContent
        obj = _dict(obj)
        for key in ("/Resources", "/OC", "/SMask", "/Mask", "/G"):
            if key in obj:
                visit(obj[key], (*path, key), ancestors)
        for key in (
            "/XObject",
            "/Properties",
            "/Pattern",
            "/Shading",
            "/Font",
            "/CharProcs",
            "/ExtGState",
        ):
            for name, child in sorted(_dict(obj.get(key)).items()):
                visit(child, (*path, key, name), ancestors)
        for name, appearance in sorted(_dict(obj.get("/AP")).items()):
            if isinstance(appearance, pikepdf.Stream):
                visit(appearance, (*path, "/AP", name), ancestors)
            else:
                for state, child in sorted(_dict(appearance).items()):
                    visit(child, (*path, "/AP", name, state), ancestors)

    for path, seed in seeds:
        visit(seed, path)
    members = tuple(sorted(memberships))
    return OptionalPage(
        groups=tuple(sorted(found)),
        memberships=members,
        sites=tuple(
            OptionalSite(
                path=path,
                group=group,
                membership=members.index(member) if member is not None else None,
            )
            for path, group, member in sorted(sites)
        ),
    )


def _link_contributions(page, indices, observed, resolve, pages):
    if not (observed.groups or observed.memberships) or not any(
        _dict(raw).get("/Subtype") == pikepdf.Name.Link for raw in _array(page.obj.get("/Annots"))
    ):
        return observed
    from iceshelf_capture.native_pdf_details import link_targets

    links, static = [], [(("/Resources",), page.resources)]
    if "/OC" in page.obj:
        static.append((("/OC",), page.obj["/OC"]))
    for raw in _array(page.obj.get("/Annots")):
        annotation = _dict(raw)
        refs = _references([((), raw)], indices)
        links.append(
            OptionalLink(
                groups=refs.groups,
                memberships=refs.memberships,
                sites=refs.sites,
                targets=link_targets(annotation, pages, resolve)
                if annotation.get("/Subtype") == pikepdf.Name.Link
                else (),
            )
        )
    if not links:
        return observed
    fixed = _references(static, indices)
    return observed.model_copy(
        update={
            "static_groups": fixed.groups,
            "static_memberships": fixed.memberships,
            "static_sites": fixed.sites,
            "links": tuple(links),
        }
    )


def _order(value, indices):
    def children(item):
        return item if isinstance(item, pikepdf.Array) else ()

    for item in _walk(value, children):
        if isinstance(item, pikepdf.Array | pikepdf.String):
            continue
        if not isinstance(item, pikepdf.Dictionary) or item.objgen not in indices:
            raise InvalidOptionalContent


def _extract(pdf, resolve):
    from iceshelf_capture.native_outline import destination_resolver
    from iceshelf_capture.native_pdf_details import page_index

    resolve = destination_resolver(pdf) if resolve is None else resolve
    page_indices = page_index(pdf)
    pages, referenced, total_bytes = [], False, 0
    # Do not assume a catalog means all references were registered in it.
    groups, indices = catalog_groups(pdf) if "/OCProperties" in pdf.Root else ((), {})
    for page in pdf.pages:
        annotations = _array(page.obj.get("/Annots"))
        if len(annotations) > MAX_GRAPH_NODES:
            raise InvalidOptionalContent
        seeds = [(("/Resources",), page.resources)]
        seeds.extend((("/Annots", str(k)), raw) for k, raw in enumerate(annotations))
        if "/OC" in page.obj:
            seeds.append((("/OC",), page.obj["/OC"]))
        observed = _references(seeds, indices)
        referenced |= bool(observed.groups or observed.memberships)
        observed = _link_contributions(page, indices, observed, resolve, page_indices)
        total_bytes += len(observed.model_dump_json().encode())
        if total_bytes > MAX_OPTIONAL_CONTENT_BYTES:
            raise InvalidOptionalContent
        pages.append(observed)
    if "/OCProperties" not in pdf.Root:
        if referenced:
            raise InvalidOptionalContent
        return OptionalContent()
    default = pdf.Root.OCProperties.get("/D")
    if not isinstance(default, pikepdf.Dictionary):
        raise InvalidOptionalContent
    base = default.get("/BaseState", pikepdf.Name.ON)
    if base not in (pikepdf.Name.ON, pikepdf.Name.OFF):
        raise InvalidOptionalContent
    on = _group_list(default.get("/ON", pikepdf.Array()), indices)
    off = _group_list(default.get("/OFF", pikepdf.Array()), indices)
    if on & off:
        raise InvalidOptionalContent
    evidence = []
    for k, group in enumerate(groups):
        name = group.get("/Name")
        if not isinstance(name, pikepdf.String):
            raise InvalidOptionalContent
        evidence.append(
            OptionalGroup(
                name_digest=sha256(encoded(serializer({})(name)).encode()),
                intent=_intent(group.get("/Intent", pikepdf.Name.View)),
                usage_digest=sha256(encoded(serializer({})(group.get("/Usage"))).encode()),
                visible=k not in off and (base == pikepdf.Name.ON or k in on),
            )
        )
        total_bytes += len(evidence[-1].model_dump_json().encode())
        if total_bytes > MAX_OPTIONAL_CONTENT_BYTES:
            raise InvalidOptionalContent
    fields = {}
    for field, key in (
        ("order", "/Order"),
        ("radio", "/RBGroups"),
        ("locked", "/Locked"),
        ("automatic", "/AS"),
    ):
        value = default.get(key, pikepdf.Array())
        if not isinstance(value, pikepdf.Array) or len(value) > MAX_GRAPH_NODES:
            raise InvalidOptionalContent
        if field == "order":
            _order(value, indices)
        elif field == "radio":
            for members in value:
                _group_list(members, indices)
        elif field == "locked":
            _group_list(value, indices)
        if field == "automatic":
            normalized = []
            for entry in value:
                if not isinstance(entry, pikepdf.Dictionary):
                    raise InvalidOptionalContent
                entry = pikepdf.Dictionary(entry)
                if entry.get("/Event") not in (
                    pikepdf.Name.View,
                    pikepdf.Name.Print,
                    pikepdf.Name.Export,
                ):
                    raise InvalidOptionalContent
                categories = entry.get("/Category")
                if not isinstance(categories, pikepdf.Array) or not 1 <= len(categories) <= 32:
                    raise InvalidOptionalContent
                if any(not isinstance(category, pikepdf.Name) for category in categories):
                    raise InvalidOptionalContent
                # An omitted /OCGs means all source groups, not all merged groups.
                if "/OCGs" not in entry:
                    entry.OCGs = pikepdf.Array(groups)
                _group_list(entry.OCGs, indices)
                normalized.append(entry)
            value = pikepdf.Array(normalized)
        fields[field] = encoded(serializer(indices)(value))
        total_bytes += len(encoded(fields[field]).encode())
        if total_bytes > MAX_OPTIONAL_CONTENT_BYTES:
            raise InvalidOptionalContent
    mode = default.get("/ListMode", pikepdf.Name.AllPages)
    if mode not in (pikepdf.Name.AllPages, pikepdf.Name.VisiblePages):
        raise InvalidOptionalContent
    result = OptionalContent(
        groups=tuple(evidence),
        pages=tuple(pages) if evidence else (),
        config=OptionalConfig(
            intent=_intent(default.get("/Intent", pikepdf.Name.View)),
            list_mode=encoded({"name": str(mode)}),
            **fields,
        ),
    )

    if len(result.model_dump_json().encode()) > MAX_OPTIONAL_CONTENT_BYTES:
        raise InvalidOptionalContent
    return result


def optional_content(pdf, resolve=None):
    """None means reject composition; no incomplete reachability result is ever returned."""
    try:
        return _extract(pdf, resolve)
    except (InvalidOptionalContent, _TraversalLimit, ValueError, TypeError, pikepdf.PdfError):
        return None
