"""Synthetic AcroForm documents generated with pikepdf; never use private documents."""

import hashlib

import pikepdf
from pikepdf import Array, Dictionary, Name, String

SECRET_NAME = "SecretFieldName"
SECRET_VALUE = "SecretFieldValue"


def key(name: str) -> str:
    """The partial-name digest the evidence stores for a /T."""
    return hashlib.sha256(name.encode()).hexdigest()


def blank(pages: int = 3, *, junk: int = 0) -> pikepdf.Pdf:
    """A new document; junk shifts object numbers to prove digests ignore numbering."""
    pdf = pikepdf.new()
    for k in range(junk):
        pdf.make_indirect(Dictionary(Junk=k))
    for _ in range(pages):
        pdf.add_blank_page(page_size=(100, 100))
    return pdf


def appearance(pdf, content: bytes = b"0 0 10 10 re f"):
    return pdf.make_stream(
        content, Type=Name.XObject, Subtype=Name.Form, BBox=Array([0, 0, 50, 20])
    )


def widget(pdf, page_number: int, *, rect=(10, 10, 60, 30), **entries):
    """An indirect widget appended to the page's /Annots; /T and /FT make it merged."""
    page = pdf.pages[page_number - 1]
    entries.setdefault("AP", Dictionary(N=appearance(pdf)))
    entries.setdefault("P", page.obj)
    annotation = pdf.make_indirect(
        Dictionary(Type=Name.Annot, Subtype=Name.Widget, Rect=Array(list(rect)), F=4, **entries)
    )
    if "/Annots" not in page.obj:
        page.obj.Annots = Array()
    page.obj.Annots.append(annotation)
    return annotation


def field(pdf, name: str | None, *kids, **entries):
    """A non-terminal or non-merged field; kids get this node as their /Parent."""
    node = pdf.make_indirect(Dictionary(**entries))
    if name is not None:
        node.T = String(name)
    if kids:
        node.Kids = Array(list(kids))
        for kid in kids:
            kid.Parent = node
    return node


def attach(pdf, *roots, **form):
    pdf.Root.AcroForm = Dictionary(Fields=Array(list(roots)), **form)


def link(pdf, page_number: int, target_page: int):
    """A GoTo link annotation, so widget positions differ from annotation positions."""
    page = pdf.pages[page_number - 1]
    annotation = pdf.make_indirect(
        Dictionary(
            Type=Name.Annot,
            Subtype=Name.Link,
            Rect=Array([0, 0, 5, 5]),
            Dest=Array([pdf.pages[target_page - 1].obj, Name.Fit]),
        )
    )
    if "/Annots" not in page.obj:
        page.obj.Annots = Array()
    page.obj.Annots.append(annotation)


def sample_form(pdf) -> pikepdf.Pdf:
    """Text field, check box, radio group over two pages, choice field, hidden field."""
    link(pdf, 1, 2)
    text = widget(
        pdf, 1, T=String(SECRET_NAME), FT=Name.Tx, V=String(SECRET_VALUE), MaxLen=40, Ff=4096
    )
    check = widget(
        pdf,
        1,
        rect=(10, 40, 30, 60),
        T=String("Agree"),
        FT=Name.Btn,
        V=Name.Yes,
        AS=Name.Yes,
        AP=Dictionary(
            N=Dictionary(Yes=appearance(pdf, b"1 g"), Off=appearance(pdf, b"0 g")),
            D=Dictionary(Yes=appearance(pdf, b"0.5 g")),
        ),
        MK=Dictionary(CA=String("4")),
    )
    first, second = widget(pdf, 1, rect=(10, 70, 20, 80)), widget(pdf, 2, rect=(10, 70, 20, 80))
    radio = field(pdf, "Choice", first, second, FT=Name.Btn, Ff=49152, V=Name.One)
    choice = widget(
        pdf,
        2,
        rect=(10, 10, 60, 30),
        T=String("Pick"),
        FT=Name.Ch,
        Opt=Array([String("alpha"), Array([String("beta"), String("Beta")])]),
        V=String("alpha"),
        Q=1,
    )
    ghost = field(pdf, "Ghost", FT=Name.Tx, V=String("hidden"))
    attach(
        pdf,
        text,
        check,
        radio,
        choice,
        ghost,
        DA=String("/Helv 0 Tf 0 g"),
        DR=Dictionary(Font=Dictionary(Helv=Dictionary(Type=Name.Font, BaseFont=Name.Helvetica))),
    )
    return pdf


def save(pdf, path):
    pdf.save(path, fix_metadata_version=False)
    return path
