"""A synthetic AcroForm with every case the #19b.3 acceptance needs; generated at test time."""

import pikepdf
from pikepdf import Array, Dictionary, Name, String

from tests.form_helpers import appearance, attach, blank, field, link, save, widget

RESOURCES = Dictionary(Font=Dictionary(Helv=Dictionary(Type=Name.Font, BaseFont=Name.Helvetica)))
GOTO_KEPT, GOTO_GONE = "JumpKept", "JumpGone"
# Output of the unchanged source: names by source page (1-based), widgets in annotation order.
PAGES = {
    1: ["Name", "Agree", "Script", "Web", "Twin"],
    2: [GOTO_KEPT, GOTO_GONE, "Pick", "Mode"],
    3: ["Mode", "Address.Street", "Address.City", "Audited"],
    4: ["Twin", "Last"],
    5: [],
}


def _shade(pdf, gray: float):
    return appearance(pdf, f"{gray} g 0 0 50 20 re f".encode())


def _goto(pdf, page: int):
    return Dictionary(S=Name.GoTo, D=Array([pdf.pages[page - 1].obj, Name.Fit]))


def acceptance_pdf(tag: str = "") -> pikepdf.Pdf:
    """Five pages; page 5 has no widgets. tag prefixes every root field name."""
    pdf = blank(5)
    link(pdf, 1, 2)  # a link first on page 1: widget positions differ from annotation positions
    T = lambda name: String(tag + name)  # noqa: E731
    text = {"FT": Name.Tx}
    name = widget(
        pdf,
        1,
        rect=(5, 80, 45, 95),
        T=T("Name"),
        V=String("Ada"),
        TU=String("Name tip"),
        BS=Dictionary(W=2, S=Name.S),
        AP=_ap(pdf, 0.2),
        **text,
    )
    agree = widget(
        pdf,
        1,
        rect=(50, 80, 70, 95),
        T=T("Agree"),
        FT=Name.Btn,
        V=Name.Yes,
        AS=Name.Yes,
        AP=Dictionary(N=Dictionary(Yes=_shade(pdf, 0.0), Off=_shade(pdf, 0.9))),
        MK=Dictionary(CA=String("4")),
    )
    script = widget(
        pdf,
        1,
        rect=(5, 55, 45, 70),
        T=T("Script"),
        V=String("s"),
        AP=_ap(pdf, 0.4),
        A=Dictionary(S=Name.JavaScript, JS=String("app.alert(1)")),
        AA=Dictionary(K=Dictionary(S=Name.JavaScript, JS=String("x"))),
        **text,
    )
    web = widget(
        pdf,
        1,
        rect=(50, 55, 95, 70),
        T=T("Web"),
        V=String("w"),
        AP=_ap(pdf, 0.6),
        A=Dictionary(S=Name.URI, URI=String("https://example.invalid/")),
        **text,
    )
    twin_first = widget(pdf, 1, rect=(5, 30, 45, 45), AP=_ap(pdf, 0.3))
    kept = widget(
        pdf, 2, rect=(5, 80, 45, 95), T=T(GOTO_KEPT), V=String("k"), AP=_ap(pdf, 0.25),
        A=_goto(pdf, 3), **text,
    )  # fmt: skip
    gone = widget(
        pdf, 2, rect=(50, 80, 95, 95), T=T(GOTO_GONE), V=String("g"), AP=_ap(pdf, 0.35),
        A=_goto(pdf, 4), **text,
    )  # fmt: skip
    pick = widget(
        pdf,
        2,
        rect=(5, 55, 45, 70),
        T=T("Pick"),
        FT=Name.Ch,
        Opt=Array([String("alpha"), Array([String("beta"), String("Beta")])]),
        V=String("beta"),
        Q=1,
        AP=_ap(pdf, 0.5),
    )
    on, off = _shade(pdf, 0.0), _shade(pdf, 0.9)
    first = widget(
        pdf,
        2,
        rect=(5, 30, 20, 45),
        AS=Name.A,
        AP=Dictionary(N=Dictionary(A=on, Off=off)),
        DA=String("/Helv 0 Tf 0 g"),
    )
    second = widget(
        pdf, 3, rect=(5, 80, 20, 95), AS=Name.Off, AP=Dictionary(N=Dictionary(B=on, Off=off))
    )
    radio = field(pdf, tag + "Mode", first, second, FT=Name.Btn, Ff=49152, V=Name.A)
    street = widget(pdf, 3, rect=(25, 80, 65, 95), T=String("Street"), V=String("Main St 1"))
    city = widget(
        pdf,
        3,
        rect=(25, 55, 65, 70),
        T=String("City"),
        V=String("Town"),
        DA=String("/Helv 8 Tf 0 g"),
    )
    street.AP, city.AP = Dictionary(N=_shade(pdf, 0.45)), Dictionary(N=_shade(pdf, 0.55))
    address = field(
        pdf,
        tag + "Address",
        street,
        city,
        FT=Name.Tx,
        DA=String("/Helv 12 Tf 0 g"),
        Ff=4096,
        TU=String("Address tip"),
        TM=String("addr"),
    )
    audited_widget = widget(pdf, 3, rect=(25, 30, 65, 45), AP=_ap(pdf, 0.65))
    audited = field(
        pdf,
        tag + "Audited",
        audited_widget,
        FT=Name.Tx,
        V=String("aud"),
        TU=String("Audit tip"),
        TM=String("audit"),
        I=Array([0]),
        Custom=Name.Kept,
        AA=Dictionary(K=Dictionary(S=Name.JavaScript, JS=String("y"))),
    )
    twin_second = widget(pdf, 4, rect=(5, 80, 45, 95), AP=_ap(pdf, 0.3))
    twin = field(pdf, tag + "Twin", twin_first, twin_second, FT=Name.Tx, V=String("both"))
    last = widget(
        pdf, 4, rect=(50, 80, 95, 95), T=T("Last"), V=String("last"), AP=_ap(pdf, 0.7), **text
    )
    ghost = field(pdf, tag + "Ghost", FT=Name.Tx, V=String("hidden"))
    attach(
        pdf,
        name, agree, script, web, kept, gone, pick, radio, address, audited, twin, last, ghost,
        DA=String("/Helv 0 Tf 0 g"),
        DR=RESOURCES,
        CO=Array([name]),
    )  # fmt: skip
    return pdf


def _ap(pdf, gray: float):
    return Dictionary(N=_shade(pdf, gray))


def acceptance_form(path, tag: str = ""):
    with acceptance_pdf(tag) as pdf:
        return save(pdf, path)
