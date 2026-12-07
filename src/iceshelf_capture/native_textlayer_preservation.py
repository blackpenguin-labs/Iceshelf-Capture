"""Child-only structural preservation checks independent of PDF object numbering."""

import pikepdf

from iceshelf_capture.errors import output_invalid
from iceshelf_capture.publication import canonical_json, sha256
from iceshelf_capture.textlayer_stream import FONT_NAME


def fingerprint(
    value, stack=(), budget=None, *, layer_pages=False, omit_contents=False, page_refs=None
):
    """Hash decoded streams and dictionaries, ignoring serialization-only filters.

    Cycles are represented by their ancestor distance, not unstable object numbers.
    Bound graph traversal separately from the process limits; reject on overflow.
    With ``omit_contents``, page dictionaries drop /Contents, /Parent, and /Rotate: the
    deskew verification allows exactly the wrapper change of /Contents, binds the
    page-tree inheritance separately, and compares /Rotate by its effective value
    (an explicit 0 equals an absent key).
    """
    budget = [100000] if budget is None else budget
    budget[0] -= 1
    if budget[0] < 0 or len(stack) > 64:
        raise output_invalid("object_graph_bound")
    identity = getattr(value, "objgen", (0, 0))
    if (
        page_refs is not None
        and isinstance(value, pikepdf.Dictionary)
        and value.get("/Type") == pikepdf.Name.Page
    ):
        if identity not in page_refs:
            raise output_invalid("textlayer_preservation")
        return ("page", page_refs[identity])
    if identity != (0, 0):
        if identity in stack:
            return ("cycle", len(stack) - stack.index(identity))
        stack = (*stack, identity)
    if isinstance(value, (pikepdf.Dictionary, pikepdf.Stream)):
        omitted = (
            {"/Length", "/Filter", "/DecodeParms"} if isinstance(value, pikepdf.Stream) else set()
        )
        items = dict(value.items())
        if layer_pages and value.get("/Type") == pikepdf.Name.Page:
            items.pop("/Contents", None)
            resources = pikepdf.Dictionary(items.get("/Resources", pikepdf.Dictionary()))
            fonts = pikepdf.Dictionary(resources.get("/Font", pikepdf.Dictionary()))
            if FONT_NAME in fonts:
                del fonts[FONT_NAME]
                if fonts:
                    resources["/Font"] = fonts
                else:
                    del resources["/Font"]
                items["/Resources"] = resources
        if omit_contents and value.get("/Type") == pikepdf.Name.Page:
            items.pop("/Contents", None)
            items.pop("/Parent", None)
            items.pop("/Rotate", None)
        entries = [
            (str(k), fingerprint(v, stack, budget, layer_pages=layer_pages, page_refs=page_refs))
            for k, v in sorted(items.items())
            if str(k) not in omitted
        ]
        if isinstance(value, pikepdf.Stream):
            try:
                return ("stream", sha256(value.read_bytes()), entries)
            except pikepdf.PdfError:
                # Image codecs such as DCT are not generalized qpdf decoders.
                # Require their encoded bytes AND codec settings to stay identical.
                return (
                    "encoded-stream",
                    sha256(value.read_raw_bytes()),
                    entries,
                    fingerprint(value.get("/Filter"), stack, budget, page_refs=page_refs),
                    fingerprint(value.get("/DecodeParms"), stack, budget, page_refs=page_refs),
                )
        return ("dict", entries)
    if isinstance(value, pikepdf.Array):
        return (
            "array",
            [
                fingerprint(v, stack, budget, layer_pages=layer_pages, page_refs=page_refs)
                for v in value
            ],
        )
    if isinstance(value, pikepdf.String):
        return ("string", bytes(value).hex())
    return str(value)


def same(a, b, anchors=((), ()), *, page_refs=(None, None)):
    return sha256(canonical_json(fingerprint(a, anchors[0], page_refs=page_refs[0]))) == sha256(
        canonical_json(fingerprint(b, anchors[1], page_refs=page_refs[1]))
    )


def check_catalog(before, after):
    """Cover the entire catalog/page graph, except intended layer modifications."""
    if fingerprint(before.Root, layer_pages=True) != fingerprint(after.Root, layer_pages=True):
        raise output_invalid("textlayer_preservation")


def check_preserved(before, page, added, *, page_refs=(None, None)):
    # Bind annotation page references to page indices, not target contents/resources:
    # those intentionally change when the target receives its own text layer.
    # The catalog and per-page checks still verify the target's actual attributes.
    for key in ("/Annots", "/MediaBox", "/CropBox", "/Rotate"):
        if not same(
            before.obj.get(key),
            page.obj.get(key),
            ((before.obj.objgen,), (page.obj.objgen,)),
            page_refs=page_refs if key == "/Annots" else (None, None),
        ):
            raise output_invalid("textlayer_preservation")
    original = pikepdf.Dictionary(before.obj.get("/Resources", pikepdf.Dictionary()))
    current = pikepdf.Dictionary(page.obj.get("/Resources", pikepdf.Dictionary()))
    if added:
        old_fonts = original.get("/Font", pikepdf.Dictionary())
        fonts = pikepdf.Dictionary(current.get("/Font", pikepdf.Dictionary()))
        if FONT_NAME in old_fonts or FONT_NAME not in fonts:
            raise output_invalid("textlayer_preservation")
        del fonts[FONT_NAME]
        if "/Font" in original:
            current["/Font"] = fonts
        elif fonts:
            raise output_invalid("textlayer_preservation")
        else:
            del current["/Font"]
    if not same(original, current):
        raise output_invalid("textlayer_preservation")
