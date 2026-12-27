"""Bounded feature detection, imported only inside the isolated native worker."""

import xml.parsers.expat
import zlib

import pikepdf

from iceshelf_capture.models import SourceDocument
from iceshelf_capture.models_features import DocumentFeaturesV4
from iceshelf_capture.native_catalog import catalog_entries

MAX_FIELD_DEPTH = 32
MAX_FIELD_NODES = 4096
MAX_XMP_BYTES = 1024 * 1024
MAX_XMP_DEPTH = 32
MAX_XMP_NODES = 4096
MAX_GRAPH_DEPTH = 32
MAX_GRAPH_NODES = 4096
PDFA_ID_NAMESPACE = "http://www.aiim.org/pdfa/ns/id/"


class _TraversalLimit(Exception):
    """An observation is unknown; callers must mark the feature conservatively."""


class _XMPScanStop(Exception):
    """Abort the bounded XMP scan: claim found, limit exceeded, or construct refused."""


def _walk(start, children):
    """Depth-first traversal without materializing child arrays or revisiting objects."""
    stack = [(iter((start,)), 0)]
    visited = set()
    nodes = 0
    while stack:
        iterator, depth = stack[-1]
        try:
            value = next(iterator)
        except StopIteration:
            stack.pop()
            continue
        nodes += 1
        if depth > MAX_GRAPH_DEPTH or nodes > MAX_GRAPH_NODES:
            raise _TraversalLimit
        identity = getattr(value, "objgen", (0, 0))
        if identity != (0, 0):
            if identity in visited:
                continue
            visited.add(identity)
        yield value
        stack.append((iter(children(value)), depth + 1))


def _signature(field) -> bool:
    """Inspect field/widget inheritance, including orphan parents and signature values."""
    visited = set()
    for _ in range(MAX_FIELD_DEPTH + 1):
        field = _dict(field)
        if not field:
            return False
        identity = getattr(field, "objgen", (0, 0))
        if identity != (0, 0):
            if identity in visited:
                return True
            visited.add(identity)
        if (
            field.get("/FT") == pikepdf.Name.Sig
            or _dict(field.get("/V")).get("/Type") == pikepdf.Name.Sig
        ):
            return True
        field = field.get("/Parent")
        if field is None:
            return False
    return True


def _action_children(action):
    if isinstance(action, pikepdf.Array):
        yield from action
    elif "/Next" in _dict(action):
        yield action["/Next"]


def _named_action(action) -> bool:
    try:
        for item in _walk(action, _action_children):
            item = _dict(item)
            if item.get("/S") == pikepdf.Name.GoTo and isinstance(
                item.get("/D"), pikepdf.Name | pikepdf.String
            ):
                return True
    except _TraversalLimit:
        return True
    return False


def _resource_children(value):
    """Follow content-bearing resources, not arbitrary page/catalog backreferences."""
    if isinstance(value, pikepdf.Array):
        yield from value
        return
    obj = _dict(value)
    for key in ("/Resources", "/OC", "/OCGs", "/VE", "/SMask", "/Mask", "/G"):
        if key in obj:
            yield obj[key]
    for key in (
        "/XObject",
        "/Properties",
        "/Pattern",
        "/Shading",
        "/Font",
        "/CharProcs",
        "/ExtGState",
    ):
        yield from _dict(obj.get(key)).values()
    # Each appearance can be a stream or a dictionary of all named appearance states.
    for appearance in _dict(obj.get("/AP")).values():
        if isinstance(appearance, pikepdf.Stream):
            yield appearance
        else:
            yield from _dict(appearance).values()


def _optional_content(resources) -> bool:
    try:
        for item in _walk(resources, _resource_children):
            if (
                "/OC" in _dict(item)
                or _dict(item).get("/Type") in (pikepdf.Name.OCG, pikepdf.Name.OCMD)
                or _properties(item)
            ):
                return True
    except _TraversalLimit:
        return True
    return False


def _dict(value):
    return value if isinstance(value, pikepdf.Dictionary | pikepdf.Stream) else {}


def _array(value):
    return value if isinstance(value, pikepdf.Array) else ()


def _javascript(action) -> bool:
    return _dict(action).get("/S") == pikepdf.Name.JavaScript


def _properties(resources) -> bool:
    return any(
        _dict(value).get("/Type") in (pikepdf.Name.OCG, pikepdf.Name.OCMD)
        for _, value in _dict(_dict(resources).get("/Properties")).items()
    )


def _pdfa_part(qualified: str) -> bool:
    """A PDF/A claim is the id namespace with local name part, never a fixed prefix."""
    namespace, _, local = qualified.partition(" ")
    return namespace == PDFA_ID_NAMESPACE and local == "part"


def _pdfa_claim_in_xmp(data: bytes) -> bool:
    """Namespace-aware bounded scan; malformed, refused, or oversized XMP claims."""
    parser = xml.parsers.expat.ParserCreate(namespace_separator=" ")
    state = {"depth": 0, "nodes": 0}

    def stop(*args):
        raise _XMPScanStop

    def start(name, attrs):
        state["depth"] += 1
        state["nodes"] += 1 + len(attrs)
        if state["depth"] > MAX_XMP_DEPTH or state["nodes"] > MAX_XMP_NODES:
            raise _XMPScanStop
        if _pdfa_part(name) or any(_pdfa_part(key) for key in attrs):
            raise _XMPScanStop

    def end(name):
        state["depth"] -= 1

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    # Refuse DTDs, entity declarations, and external entities; never expand them.
    parser.StartDoctypeDeclHandler = stop
    parser.EntityDeclHandler = stop
    parser.ExternalEntityRefHandler = stop
    parser.SetParamEntityParsing(xml.parsers.expat.XML_PARAM_ENTITY_PARSING_NEVER)
    try:
        parser.Parse(data, True)
    except (
        xml.parsers.expat.ExpatError,
        _XMPScanStop,
        # Unknown encoding declarations and runaway namespace expansion are
        # undecidable, not evidence of an absent claim.
        LookupError,
        MemoryError,
    ):
        return True
    return False


def _pdfa_claim(stream) -> bool:
    if not isinstance(stream, pikepdf.Stream):
        return False
    # Unknown metadata counts as a claim, never as an input rejection. Bound both
    # encoded and decoded data without asking qpdf to inflate arbitrary XMP.
    try:
        length = stream.get("/Length")
        if type(length) is not int or not 0 <= length <= MAX_XMP_BYTES:
            return True
        filters = stream.get("/Filter")
        if isinstance(filters, pikepdf.Array) and len(filters) == 1:
            filters = filters[0]
        if filters is not None and filters != pikepdf.Name.FlateDecode:
            return True
        data = stream.read_raw_bytes()
        if len(data) > MAX_XMP_BYTES:
            return True
        if filters == pikepdf.Name.FlateDecode:
            decoder = zlib.decompressobj()
            data = decoder.decompress(data, MAX_XMP_BYTES + 1)
            if len(data) > MAX_XMP_BYTES or not decoder.eof:
                return True
        return _pdfa_claim_in_xmp(data)
    except (pikepdf.PdfError, zlib.error, ValueError, TypeError, OverflowError):
        return True


def detect(
    pdf: pikepdf.Pdf,
    source: SourceDocument,
    resolve=None,
    *,
    optional_content_problem=None,
    form_problem=None,
) -> DocumentFeaturesV4:
    """Read-only feature evidence; resolve is an optional shared destination resolver."""
    root = pdf.Root
    form = _dict(root.get("/AcroForm"))
    fields = _array(form.get("/Fields"))
    acroform = bool(fields)
    signatures = "/Perms" in root or bool(form.get("/SigFlags", 0))
    # Iterate by index rather than copying a potentially huge field array onto a stack.
    stack = [(fields, 0, 0)]
    nodes = 0
    while stack:
        siblings, index, depth = stack.pop()
        if index >= len(siblings):
            continue
        if depth > MAX_FIELD_DEPTH or nodes >= MAX_FIELD_NODES:
            acroform = signatures = True
            break
        nodes += 1
        field = _dict(siblings[index])
        signatures |= _signature(field)
        stack.append((siblings, index + 1, depth))
        stack.append((_array(field.get("/Kids")), 0, depth + 1))

    optional = "/OCProperties" in root
    named_pages, action_pages = [], []
    for number, page in enumerate(pdf.pages, 1):
        if "/AA" in page.obj:
            action_pages.append(number)
        resources = _dict(page.resources)
        optional |= _optional_content(resources)
        named_link = False
        for raw in _array(page.obj.get("/Annots")):
            annotation = _dict(raw)
            widget = annotation.get("/Subtype") == pikepdf.Name.Widget
            acroform |= widget
            signatures |= _signature(annotation) if widget else False
            optional |= _optional_content(annotation)
            if annotation.get("/Subtype") == pikepdf.Name.Link:
                destination = annotation.get("/Dest")
                named_link |= isinstance(destination, pikepdf.Name | pikepdf.String) or (
                    _named_action(annotation.get("/A"))
                )
        if named_link:
            named_pages.append(number)
    if resolve is None:
        from iceshelf_capture.native_outline import destination_resolver

        resolve = destination_resolver(pdf)
    from iceshelf_capture.native_pdf_details import page_details

    _, struct_pages, dead_pages = page_details(pdf, resolve)
    names = _dict(root.get("/Names"))
    return DocumentFeaturesV4(
        schema_version="features/4",
        source=source,
        catalog=catalog_entries(root),
        signatures=signatures,
        acroform=acroform,
        xfa="/XFA" in form,
        structure_tree="/StructTreeRoot" in root
        or _dict(root.get("/MarkInfo")).get("/Marked") is True,
        optional_content=optional,
        optional_content_configs="/Configs" in _dict(root.get("/OCProperties")),
        optional_content_problem=optional_content_problem,
        form_problem=form_problem,
        embedded_files="/EmbeddedFiles" in names or "/AF" in root,
        javascript="/JavaScript" in names
        or _javascript(root.get("/OpenAction"))
        or any(_javascript(value) for _, value in _dict(root.get("/AA")).items()),
        open_action="/OpenAction" in root,
        outlines="/First" in _dict(root.get("/Outlines")),
        named_destinations="/Dests" in names or "/Dests" in root,
        page_labels="/PageLabels" in root,
        output_intents=bool(_array(root.get("/OutputIntents"))),
        portfolio="/Collection" in root,
        pdfa_claim=_pdfa_claim(root.get("/Metadata")),
        metadata="/Metadata" in root or bool(_dict(pdf.trailer.get("/Info"))),
        named_destination_link_pages=tuple(named_pages),
        page_action_pages=tuple(action_pages),
        struct_parent_pages=struct_pages,
        dead_link_pages=dead_pages,
    )
