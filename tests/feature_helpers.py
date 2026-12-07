"""Synthetic PDF feature builders; never use private documents."""

import zlib
from pathlib import Path

import pikepdf
from pikepdf import Array, Dictionary, Name, String

PDFA_ID_NAMESPACE = "http://www.aiim.org/pdfa/ns/id/"

# Namespace expansion is bounded by address space, not by the node cap: Expat
# materializes namespace bindings before the first start element callback.
XMP_NAMESPACE_EXPANSION = (
    b'<r xmlns:p="'
    + b"urn:"
    + b"x" * 262140
    + b'"'
    + b"".join(b' p:a%d=""' % i for i in range(2048))
    + b"/>"
)

# Namespace-declared XMP: a PDF/A claim is the id namespace, not a fixed prefix.
XMP_CONTENT = {
    "pdfa_attribute": (
        b'<rdf:Description xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"'
        b' xmlns:pdfaid="http://www.aiim.org/pdfa/ns/id/" pdfaid:part="2"/>'
    ),
    "pdfa_element": (
        b'<pdfaid:part xmlns:pdfaid="http://www.aiim.org/pdfa/ns/id/">2</pdfaid:part>'
    ),
    "pdfa_alt_attribute": (
        b'<rdf:Description xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"'
        b' xmlns:alt="http://www.aiim.org/pdfa/ns/id/" alt:part="2"/>'
    ),
    "pdfa_alt_element": (b'<alt:part xmlns:alt="http://www.aiim.org/pdfa/ns/id/">2</alt:part>'),
    "pdfa_default_ns": b'<part xmlns="http://www.aiim.org/pdfa/ns/id/">2</part>',
    "pdfa_wrong_ns_element": (
        b'<pdfaid:part xmlns:pdfaid="http://example.invalid/ns">2</pdfaid:part>'
    ),
    "pdfa_wrong_ns_attribute": (
        b'<rdf:Description xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"'
        b' xmlns:pdfaid="http://example.invalid/ns" pdfaid:part="2"/>'
    ),
    "pdfa_deep_xml": b"<d>" * 40 + b"synthetic" + b"</d>" * 40,
    "pdfa_many_nodes": b"<r>" + b"<e/>" * 4097 + b"</r>",
    "pdfa_malformed_xml": b"<synthetic>",
    "pdfa_entity": b'<!DOCTYPE r [<!ENTITY e "synthetic">]><r>&e;</r>',
    "pdfa_external_entity": b'<!DOCTYPE r SYSTEM "synthetic.dtd"><r/>',
    "pdfa_namespace_expansion": XMP_NAMESPACE_EXPANSION,
    "metadata": b"<synthetic/>",
    "large_xmp": b" " * (1024 * 1024 + 1),
}


def add_feature(pdf, variant):
    root, page = pdf.Root, pdf.pages[0].obj
    if variant in ("signatures", "acroform"):
        # The named hidden field is well-formed form evidence; the unnamed signature is not.
        field = (
            Dictionary(FT=Name.Sig)
            if variant == "signatures"
            else Dictionary(T=String("field"), FT=Name.Tx)
        )
        root.AcroForm = Dictionary(Fields=Array([field]))
    elif variant == "sigflags":
        root.AcroForm = Dictionary(SigFlags=1)
    elif variant == "perms":
        root.Perms = Dictionary()
    elif variant in ("widget", "sigwidget"):
        page.Annots = Array(
            [Dictionary(Subtype=Name.Widget, FT=Name.Sig if variant == "sigwidget" else Name.Tx)]
        )
    elif variant in ("deep_fields", "many_fields", "cyclic_fields"):
        field = pdf.make_indirect(Dictionary())
        root.AcroForm = Dictionary(Fields=Array([field]))
        if variant == "cyclic_fields":
            field.Kids = Array([field])
        elif variant == "many_fields":
            field.Kids = Array([Dictionary() for _ in range(4100)])
        else:
            for _ in range(35):
                child = pdf.make_indirect(Dictionary())
                field.Kids = Array([child])
                field = child
    elif variant == "xfa":
        if "/AcroForm" not in root:
            root.AcroForm = Dictionary()
        root.AcroForm.XFA = String("synthetic")
    elif variant == "structure_tree":
        root.StructTreeRoot = Dictionary()
    elif variant == "marked":
        root.MarkInfo = Dictionary(Marked=True)
    elif variant == "optional_content":
        root.OCProperties = Dictionary()
    elif variant in ("properties", "xobject_properties"):
        resources = Dictionary(Properties=Dictionary(Layer=Dictionary(Type=Name.OCMD)))
        if variant == "properties":
            page.Resources = resources
        else:
            xobject = pdf.make_stream(b"")
            xobject.Subtype = Name.Form
            xobject.Resources = resources
            page.Resources = Dictionary(XObject=Dictionary(Form=xobject))
    elif variant == "annotation_oc":
        page.Annots = Array([Dictionary(Subtype=Name.Text, OC=Dictionary(Type=Name.OCG))])
    elif variant == "embedded_files":
        root.Names = Dictionary(EmbeddedFiles=Dictionary())
    elif variant == "af":
        root.AF = Array()
    elif variant == "javascript":
        root.Names = Dictionary(JavaScript=Dictionary())
    elif variant in ("open_js", "aa_js"):
        action = Dictionary(S=Name.JavaScript, JS=String("void(0)"))
        if variant == "open_js":
            root.OpenAction = action
        else:
            root.AA = Dictionary(WC=action)
    elif variant == "open_action":
        root.OpenAction = Array([pdf.pages[0].obj, Name.Fit])
    elif variant == "outlines":
        with pdf.open_outline() as outline:
            outline.root.append(pikepdf.OutlineItem("synthetic", 0))
    elif variant == "empty_outlines":
        root.Outlines = Dictionary()
    elif variant == "named_destinations":
        root.Names = Dictionary(Dests=Dictionary())
    elif variant == "legacy_dests":
        root.Dests = Dictionary()
    elif variant == "page_labels":
        root.PageLabels = Dictionary()
    elif variant == "output_intents":
        root.OutputIntents = Array([Dictionary()])
    elif variant == "empty_output_intents":
        root.OutputIntents = Array()
    elif variant == "portfolio":
        root.Collection = Dictionary()
    elif variant in XMP_CONTENT:
        root.Metadata = pdf.make_stream(XMP_CONTENT[variant])
    elif variant == "pdfa_inflated_xmp":
        stream = pdf.make_stream(b"")
        stream.write(zlib.compress(b" " * (1024 * 1024 + 1)), filter=Name.FlateDecode)
        root.Metadata = stream
    elif variant == "info":
        pdf.docinfo.Title = "synthetic"
    elif variant.startswith("link_"):
        target = (
            Array([pdf.pages[0].obj, Name.Fit])
            if variant.endswith("array")
            else String("target")
            if variant.endswith("string")
            else Name.Target
        )
        link = Dictionary(Subtype=Name.Link)
        if "goto" in variant:
            link.A = Dictionary(S=Name.GoTo, D=target)
        else:
            link.Dest = target
        page.Annots = Array([link])
    elif variant == "page_action":
        page.AA = Dictionary()
    elif variant != "plain":
        raise AssertionError(variant)


def make_feature_pdf(path: Path, *variants: str) -> Path:
    with pikepdf.Pdf.new() as pdf:
        pdf.add_blank_page()
        for variant in variants:
            add_feature(pdf, variant)
        pdf.save(path, fix_metadata_version=False)
    return path
