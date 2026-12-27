"""Bounded, read-only AcroForm extraction inside the native worker."""

from decimal import Decimal
from typing import NamedTuple

import pikepdf

from iceshelf_capture.models_form import (
    MAX_WIDGETS,
    FormEvidence,
    FormField,
    FormResource,
    FormWidget,
    LinkAction,
)
from iceshelf_capture.native_features import (
    MAX_FIELD_DEPTH,
    MAX_FIELD_NODES,
    MAX_GRAPH_DEPTH,
    _array,
    _dict,
    _TraversalLimit,
)
from iceshelf_capture.native_form_actions import form_action_links, has_form_actions
from iceshelf_capture.publication import canonical_json, sha256

# Leave ample room in the 8 MiB response for inventory, outlines, and layers.
MAX_FORM_EVIDENCE_BYTES = 3 * 1024 * 1024
# Shared budgets of one extraction for hashing appearance and resource structures.
MAX_HASH_VISITS = 1 << 20
MAX_HASH_BYTES = 64 * 1024 * 1024
MAX_HASH_DEPTH = 2 * MAX_GRAPH_DEPTH
# Stream keys that describe the encoding, not the content.
ENCODING_KEYS = ("/Length", "/Filter", "/DecodeParms", "/DL")
MAX_PLAIN_DEPTH = 4
INHERITED = ("/FT", "/Ff", "/V", "/DV", "/DA", "/Q", "/MaxLen")
# Stream filters whose data cannot be decoded here (images); such streams hash raw.
UNDECODED_FILTERS = ("/DCTDecode", "/DCT", "/JPXDecode", "/JBIG2Decode", "/CCITTFaxDecode", "/CCF")
# A widget kid keeps its own /DA and /Q; on a merged field they are the field's effective ones.
PRESENTATION_KEYS = ("/BS", "/Border", "/H")
KID_PRESENTATION_KEYS = ("/DA", "/Q")
# Field keys vs annotation keys. A separate field node or ancestor is not an annotation, so
# every key except these is field data (/TU, /TM, /I, /DS, /RV, /TI, /Lock, /SV, an /Opt of an
# ancestor, unknown keys) and is rebuilt on the same node. The rest is structure (/T is the
# path, /Parent and /Kids are rebuilt), actions (removed), or pushed down onto terminals as
# effective attributes. /Opt is not inheritable: only a terminal's own counts.
STRUCTURE_KEYS = ("/T", "/Parent", "/Kids", "/A", "/AA", "/Next", *INHERITED)
# A merged field/widget is also an annotation (/Subtype /Rect /AP /AS /F /MK /P /Border /BS /H
# /StructParent /NM /M /C /CA /Contents /OC ...): those are covered by the widget evidence or
# kept as copied, so only these known field-level keys count for it.
MERGED_FIELD_KEYS = ("/TU", "/TM", "/I", "/DS", "/RV", "/TI", "/Lock", "/SV")


class FormTerminal(NamedTuple):
    """A terminal field of the source, for the composition that rebuilds it."""

    # Field nodes root first, all with a /T; the last is the terminal.
    nodes: tuple
    # Effective /FT, /Ff, /V, /DV, /DA, /Q, /MaxLen, /Opt (AcroForm-level /DA and /Q included).
    effective: dict
    # (widget annotation, its evidence) in /Kids order; the terminal itself when merged.
    widgets: tuple
    merged: bool


class InvalidForm(ValueError):
    """Malformed, ambiguous, or out-of-budget form semantics."""


def partial_name(value) -> str:
    """Digest of a partial name's text, equal across PDFDocEncoding and UTF-16BE spellings.

    The spec forbids periods in partial names; one would make full names ambiguous. An empty
    name, or text that does not decode strictly (lone surrogates, an odd UTF-16 length,
    undefined PDFDocEncoding bytes, which the lenient decoder drops or replaces), has no
    reliable identity.
    """
    if not isinstance(value, pikepdf.String):
        raise InvalidForm
    raw, text = bytes(value), str(value)
    try:
        if raw.startswith(b"\xfe\xff"):
            strict = raw[2:].decode("utf-16-be")
        elif raw.startswith(b"\xef\xbb\xbf"):
            strict = raw[3:].decode("utf-8")
        else:
            strict = text
        encoded = text.encode("utf-8")
    except UnicodeError:
        raise InvalidForm from None
    if not text or strict != text or "\ufffd" in text or "." in text:
        raise InvalidForm
    return sha256(encoded)


def plain_value(value, depth=0) -> None:
    """Null, bool, number, string, name, or arrays of those (nesting bounded), else invalid.

    Only such values are copied onto rebuilt field nodes: a dictionary or stream in a field
    key could pull content of an excluded page into the output.
    """
    if depth > MAX_PLAIN_DEPTH:
        raise InvalidForm
    if value is None or isinstance(
        value, bool | int | Decimal | float | pikepdf.String | pikepdf.Name
    ):
        return
    if isinstance(value, pikepdf.Array):
        for item in value:
            plain_value(item, depth + 1)
        return
    raise InvalidForm


def _number(value) -> str:
    number = Decimal(str(value))
    return str(int(number)) if number == number.to_integral_value() else format(number, "f")


class _Hasher:
    """Content digests of PDF values.

    The same content gives the same digest across object numbers, direct or indirect
    placement, and stream encodings. Containers hash to a digest of their own, so shared
    objects are hashed once and a cycle fails closed.
    """

    def __init__(self):
        self.memo, self.visits, self.size = {}, 0, 0

    def __call__(self, value):
        if value is None:
            return None
        return sha256(canonical_json(self._value(value, (), 0)))

    def keys(self, entries):
        """One digest over a dictionary of key -> value (the dictionary itself is not hashed)."""
        return sha256(
            canonical_json({k: self._value(v, (), 0) for k, v in sorted(entries.items())})
        )

    def _spend(self, count):
        self.size += count
        if self.size > MAX_HASH_BYTES:
            raise InvalidForm

    def _value(self, value, ancestors, depth):
        self.visits += 1
        if self.visits > MAX_HASH_VISITS or depth > MAX_HASH_DEPTH:
            raise InvalidForm
        if value is None:
            return None
        if isinstance(value, bool):
            return {"bool": value}
        if isinstance(value, int):
            return {"number": str(value)}
        if isinstance(value, Decimal | float):
            return {"number": _number(value)}
        if isinstance(value, pikepdf.Name):
            return {"name": str(value)}
        if isinstance(value, pikepdf.String):
            raw = bytes(value)
            self._spend(len(raw))
            return {"text": raw.hex()}
        if not isinstance(value, pikepdf.Array | pikepdf.Dictionary | pikepdf.Stream):
            raise InvalidForm
        identity = value.objgen
        if identity != (0, 0):
            if identity in self.memo:
                return {"h": self.memo[identity]}
            if identity in ancestors:
                raise InvalidForm
            ancestors = (*ancestors, identity)
        digest = sha256(canonical_json(self._container(value, ancestors, depth)))
        if identity != (0, 0):
            self.memo[identity] = digest
        return {"h": digest}

    def _container(self, value, ancestors, depth):
        if isinstance(value, pikepdf.Array):
            return [self._value(item, ancestors, depth + 1) for item in value]
        if _dict(value).get("/Type") in (pikepdf.Name.Page, pikepdf.Name.Pages):
            raise InvalidForm  # never pull page tree structure into a form digest
        encoding = ENCODING_KEYS if isinstance(value, pikepdf.Stream) else ()
        content = {
            key: self._value(item, ancestors, depth + 1)
            for key, item in sorted(value.items())
            if key not in encoding
        }
        if isinstance(value, pikepdf.Stream):
            return self._stream(value, content, ancestors, depth)
        return content

    def _stream(self, value, content, ancestors, depth):
        """Decoded bytes, or raw bytes plus the exact filters when they cannot be decoded."""
        filters = value.get("/Filter")
        names = [str(f) for f in (filters if isinstance(filters, pikepdf.Array) else [filters])]
        data = None
        if not any(name in UNDECODED_FILTERS for name in names):
            try:
                data = value.read_bytes()
            except pikepdf.PdfError:
                data = None
        if data is not None:
            self._spend(len(data))
            return {"stream": content, "data": sha256(data)}
        raw = value.read_raw_bytes()
        self._spend(len(raw))
        encoding = {
            key: self._value(value.get(key), ancestors, depth + 1)
            for key in ("/Filter", "/DecodeParms")
        }
        return {"stream": content, "raw": sha256(raw), "encoding": encoding}


def _flags(value) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value < 2**32:
        raise InvalidForm
    return value


def _placements(pdf):
    """Widget annotation identity -> [(page number, position among that page's widgets)]."""
    placements, total = {}, 0
    for number, page in enumerate(pdf.pages, 1):
        position = 0
        for raw in _array(page.obj.get("/Annots")):
            if _dict(raw).get("/Subtype") != pikepdf.Name.Widget:
                continue
            total += 1
            if total > MAX_WIDGETS or raw.objgen == (0, 0):
                raise InvalidForm  # a direct widget cannot belong to exactly one field
            placements.setdefault(raw.objgen, []).append((number, position))
            position += 1
    return placements


class _Extractor:
    def __init__(self, pdf, resolve, form):
        from iceshelf_capture.native_pdf_details import page_index

        self.pdf, self.resolve, self.form = pdf, resolve, form
        self.pages = page_index(pdf)
        self.page_ids = [page.obj.objgen for page in pdf.pages]
        self.placements = _placements(pdf)
        self.hasher = _Hasher()
        self.fields, self.seen, self.widgets, self.nodes = [], set(), set(), 0
        self.terminals = []

    def widget(self, annotation, merged):
        from iceshelf_capture.native_pdf_details import link_targets

        identity = annotation.objgen
        if identity in self.widgets or len(self.placements.get(identity, ())) != 1:
            raise InvalidForm
        self.widgets.add(identity)
        page, position = self.placements[identity][0]
        if "/P" in annotation and (
            not isinstance(annotation["/P"], pikepdf.Dictionary)
            or annotation["/P"].objgen != self.page_ids[page - 1]
        ):
            raise InvalidForm
        rect = _array(annotation.get("/Rect"))
        if len(rect) != 4 or any(
            isinstance(v, bool) or not isinstance(v, int | float | Decimal) for v in rect
        ):
            raise InvalidForm
        state, appearance = annotation.get("/AS"), annotation.get("/AP")
        characteristics = annotation.get("/MK")
        keys = PRESENTATION_KEYS if merged else (*PRESENTATION_KEYS, *KID_PRESENTATION_KEYS)
        presentation = {k: annotation[k] for k in keys if k in annotation}
        if (
            (state is not None and not isinstance(state, pikepdf.Name))
            or (appearance is not None and not isinstance(appearance, pikepdf.Dictionary))
            or (characteristics is not None and not isinstance(characteristics, pikepdf.Dictionary))
        ):
            raise InvalidForm
        # Only an in-document GoTo without a chain is kept; everything else is removed.
        actions, goto = "/AA" in annotation or "/Dest" in annotation, None
        action = annotation.get("/A")
        if action is not None:
            if (
                isinstance(action, pikepdf.Dictionary)
                and action.get("/S") == pikepdf.Name.GoTo
                and "/Next" not in action
                and "/Dest" not in annotation
            ):
                targets = link_targets(annotation, self.pages, self.resolve)
                goto = targets[0] if len(targets) == 1 else None
            actions |= goto is None
        return FormWidget(
            page=page,
            position=position,
            rect=tuple(float(v) for v in rect),
            flags=_flags(annotation.get("/F", 0)),
            state_digest=self.hasher(state),
            appearance_digest=self.hasher(appearance),
            characteristics_digest=self.hasher(characteristics),
            presentation_digest=self.hasher.keys(presentation) if presentation else None,
            goto=goto,
            actions=actions,
        )

    def extras(self, node, merged):
        """Digest of the field-level keys of one node, None when it has none."""
        keys = [
            k
            for k in sorted(node.keys())
            if (k in MERGED_FIELD_KEYS if merged else k not in STRUCTURE_KEYS)
        ]
        for k in keys:
            plain_value(node[k])
        return self.hasher.keys({k: node[k] for k in keys}) if keys else None

    def terminal(self, inherited, path, actions, widget_nodes, chain, merged, extras):
        if not path:
            raise InvalidForm  # a field without any partial name has no identity
        field_type = inherited.get("/FT")
        if field_type not in (pikepdf.Name.Btn, pikepdf.Name.Tx, pikepdf.Name.Ch, pikepdf.Name.Sig):
            raise InvalidForm
        # AcroForm-level /DA and /Q are defaults; the effective values go on the field.
        default = {k: self.form[k] for k in ("/DA", "/Q") if k in self.form}
        effective = {**default, **inherited}
        if "/Opt" in chain[-1]:
            effective["/Opt"] = chain[-1]["/Opt"]  # not inheritable
        for value in effective.values():
            plain_value(value)
        string, quadding = effective.get("/DA"), effective.get("/Q")
        max_length = effective.get("/MaxLen")
        for value, kind in ((string, pikepdf.String), (quadding, int), (max_length, int)):
            if value is not None and (isinstance(value, bool) or not isinstance(value, kind)):
                raise InvalidForm
        widgets = tuple(self.widget(w, merged) for w in widget_nodes)
        self.fields.append(
            FormField(
                path=path,
                field_type=str(field_type).removeprefix("/"),
                flags=_flags(effective.get("/Ff", 0)),
                value_digest=self.hasher(effective.get("/V")),
                default_digest=self.hasher(effective.get("/DV")),
                appearance_string_digest=self.hasher(string),
                options_digest=self.hasher(effective.get("/Opt")),
                quadding=quadding,
                max_length=max_length,
                actions=actions,
                extra_digest=None if not any(extras) else sha256(canonical_json(extras)),
                widgets=widgets,
            )
        )
        self.terminals.append(
            FormTerminal(chain, effective, tuple(zip(widget_nodes, widgets, strict=True)), merged)
        )

    def visit(self, node, inherited, path, depth, actions, chain, extras):
        self.nodes += 1
        if self.nodes > MAX_FIELD_NODES or depth > MAX_FIELD_DEPTH:
            raise InvalidForm
        # Every field node has a partial name, so a pruned tree keeps its full names.
        if not isinstance(node, pikepdf.Dictionary) or "/T" not in node:
            raise InvalidForm
        chain = (*chain, node)
        if node.objgen != (0, 0):
            if node.objgen in self.seen:
                raise InvalidForm
            self.seen.add(node.objgen)
        path = (*path, partial_name(node["/T"]))
        inherited = {**inherited, **{k: node[k] for k in INHERITED if k in node}}
        merged = node.get("/Subtype") == pikepdf.Name.Widget
        extras = (*extras, self.extras(node, merged))
        if "/Kids" in node and not isinstance(node["/Kids"], pikepdf.Array):
            raise InvalidForm
        children, widgets = [], []
        for kid in _array(node.get("/Kids")):
            if not isinstance(kid, pikepdf.Dictionary):
                raise InvalidForm
            # An inconsistent /Parent would make other readers see a different hierarchy.
            if "/Parent" in kid and getattr(kid["/Parent"], "objgen", None) != node.objgen:
                raise InvalidForm
            if "/T" in kid:
                children.append(kid)
            elif "/Kids" in kid or kid.get("/Subtype") != pikepdf.Name.Widget:
                raise InvalidForm
            else:
                widgets.append(kid)
        if (children and widgets) or (merged and (children or widgets)):
            raise InvalidForm  # fields and widgets mixed, or a widget that also has kids
        # A merged field/widget carries its /A and /AA as widget actions, not field actions.
        actions |= not merged and ("/A" in node or "/AA" in node)
        if children:
            self.children(children, inherited, path, depth, actions, chain, extras)
        else:
            self.terminal(
                inherited, path, actions, [node] if merged else widgets, chain, merged, extras
            )

    def children(self, nodes, inherited, path, depth, actions, chain, extras):
        if any(not isinstance(n, pikepdf.Dictionary) for n in nodes):
            raise InvalidForm
        names = [partial_name(n["/T"]) for n in nodes if "/T" in n]
        if len(set(names)) != len(names):
            raise InvalidForm  # duplicate sibling partial names
        for child in nodes:
            self.visit(child, inherited, path, depth + 1, actions, chain, extras)

    def resources(self):
        defaults = self.form.get("/DR")
        if defaults is not None and not isinstance(defaults, pikepdf.Dictionary):
            raise InvalidForm
        result = []
        for category, group in sorted(_dict(defaults).items()):
            if isinstance(group, pikepdf.Dictionary):
                result.extend(
                    FormResource(category=category, name=name, digest=self.hasher(item))
                    for name, item in sorted(group.items())
                )
            else:
                result.append(FormResource(category=category, name="", digest=self.hasher(group)))
        return tuple(result)

    def outside_actions(self):
        """The form actions outside of fields and widgets, as FormEvidence entries."""
        pages, links = [], []
        for number, page in enumerate(self.pdf.pages, 1):
            if has_form_actions(page.obj):
                pages.append(number)
            links.extend(LinkAction(page=number, position=k) for k in form_action_links(page.obj))
        return {"page_actions": tuple(pages), "link_actions": tuple(links)}

    def run(self):
        roots = self.form.get("/Fields")
        if roots is not None and not isinstance(roots, pikepdf.Array):
            raise InvalidForm
        if not roots:
            if self.placements:
                raise InvalidForm  # widgets whose field root is not in /Fields
            return FormEvidence(**self.outside_actions()), ()
        self.children(list(roots), {}, (), -1, False, (), ())
        if set(self.placements) != self.widgets:
            raise InvalidForm  # widgets whose field root is not in /Fields
        need = self.form.get("/NeedAppearances", False)
        if not isinstance(need, bool):
            raise InvalidForm
        evidence = FormEvidence(
            fields=tuple(self.fields),
            need_appearances=need,
            resources=self.resources(),
            calculation_order="/CO" in self.form,
            **self.outside_actions(),
        )
        return evidence, tuple(self.terminals)


def _extract(pdf, resolve):
    from iceshelf_capture.native_outline import destination_resolver

    resolve = destination_resolver(pdf) if resolve is None else resolve
    form = pdf.Root.get("/AcroForm")
    if form is not None and not isinstance(form, pikepdf.Dictionary):
        raise InvalidForm
    result, terminals = _Extractor(pdf, resolve, _dict(form)).run()
    if len(result.model_dump_json().encode()) > MAX_FORM_EVIDENCE_BYTES:
        raise InvalidForm
    return result, terminals


def form_structure(pdf, resolve=None):
    """(evidence, terminal fields) or None; None means reject composition."""
    try:
        return _extract(pdf, resolve)
    except (InvalidForm, _TraversalLimit, ValueError, TypeError, OverflowError, pikepdf.PdfError):
        return None


def form_evidence(pdf, resolve=None):
    """None means reject composition; no incomplete form result is ever returned."""
    structure = form_structure(pdf, resolve)
    return None if structure is None else structure[0]
