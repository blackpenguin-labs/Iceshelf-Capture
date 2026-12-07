"""Review round: partial-name identity, indirect scalars, accepted sources, undecodable streams."""

import pikepdf
import pytest
from pikepdf import Array, Dictionary, Name, String

from iceshelf_capture.batch_compose import create_batch_plan, parse_layout
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.execution import apply_plan
from iceshelf_capture.form_planning import plan_form
from iceshelf_capture.models_form import form_digest
from iceshelf_capture.native_form import form_evidence
from iceshelf_capture.planning import create_plan
from tests.form_helpers import appearance, attach, blank, field, key, save, widget
from tests.form_output_checks import audit, removed
from tests.form_pdfium import read_form
from tests.test_form_acceptance import observed

UTF16_NAME = b"\xfe\xff\x00N\x00a\x00m\x00e"
TWO = parse_layout(b'{"schema_version":"layout/1","outputs":[{"pages":["1:1","2:1"]}]}')


def named(path, raw, value):
    with blank(1) as pdf:
        attach(pdf, widget(pdf, 1, T=String(raw), FT=Name.Tx, V=String(value)))
        return save(pdf, path)


def test_names_are_compared_as_text_not_as_bytes(tmp_path):
    ascii_form, utf16_form = (
        named(tmp_path / "a.pdf", b"Name", "Ada"),
        named(tmp_path / "b.pdf", UTF16_NAME, "Bob"),
    )
    with pikepdf.open(ascii_form) as a, pikepdf.open(utf16_form) as b:
        assert form_evidence(a).fields[0].path == form_evidence(b).fields[0].path == (key("Name"),)
        with pytest.raises(CaptureError, match=r"Input 1 and input 2 .* same name"):
            plan_form([form_evidence(a), form_evidence(b)], [(0, 1), (1, 1)])
    with pytest.raises(CaptureError, match=r"same name"):
        create_batch_plan([ascii_form, utf16_form], TWO)


def test_sibling_spellings_of_one_name_are_duplicates():
    with blank(1) as pdf:
        one = widget(pdf, 1, T=String(b"Name"), FT=Name.Tx)
        two = widget(pdf, 1, T=String(UTF16_NAME), FT=Name.Tx)
        attach(pdf, one, two)
        assert form_evidence(pdf) is None


def test_a_period_in_a_partial_name_is_a_problem_and_cannot_hide_a_collision(tmp_path):
    with blank(1) as pdf:
        leaf = widget(pdf, 1, T=String("b"), FT=Name.Tx, V=String("Ada"))
        attach(pdf, field(pdf, "a", leaf))
        nested = save(pdf, tmp_path / "nested.pdf")
    with blank(1) as pdf:
        attach(pdf, widget(pdf, 1, T=String("a.b"), FT=Name.Tx, V=String("Bob")))
        dotted = save(pdf, tmp_path / "dotted.pdf")
        assert form_evidence(pdf) is None
    with pytest.raises(CaptureError, match=r"form fields \(malformed"):
        create_batch_plan([nested, dotted], TWO)


def reorder(source, tmp_path, name="out"):
    apply_plan(create_plan(source, order=(2, 1)), source, tmp_path / name)
    return tmp_path / name / "result.pdf"


def test_indirect_scalars_are_copied_by_value(tmp_path):
    with blank(2) as pdf:
        leaf = widget(pdf, 1, FT=Name.Tx)
        leaf.T = pdf.make_indirect(String("leaf"))
        leaf.V = pdf.make_indirect(String("val"))
        leaf.DA = pdf.make_indirect(String("/Helv 0 Tf 0 g"))
        leaf.FT = pdf.make_indirect(Name.Tx)
        root = field(pdf, None, leaf, TU=pdf.make_indirect(String("tip")))
        root.T = pdf.make_indirect(String("root"))
        separate_kid = widget(pdf, 2)
        separate = field(pdf, None, separate_kid, FT=Name.Tx, V=pdf.make_indirect(String("sv")))
        separate.T = pdf.make_indirect(String("separate"))
        attach(pdf, root, separate)
        source = save(pdf, tmp_path / "indirect.pdf")
    result = reorder(source, tmp_path)
    before, after = read_form(source), read_form(result)
    assert after == [before[1], before[0]] and after[1][0][0] == "root.leaf"
    assert after[1][0][2] == "val" and after[0][0][2] == "sv"
    audit(result)
    with pikepdf.open(result) as pdf:
        tip = pdf.Root.AcroForm.Fields[0].TU
        assert str(tip) == "tip" and not tip.is_indirect


def test_sources_with_stale_destinations_or_large_structures_are_accepted(tmp_path):
    with blank(2) as pdf:
        attach(pdf, widget(pdf, 1, T=String("t"), FT=Name.Tx, V=String("v")))
        stale = pdf.make_indirect(Dictionary(Type=Name.Page, MediaBox=Array([0, 0, 10, 10])))
        pdf.Root.Dests = Dictionary(Old=Array([stale, Name.Fit]))
        elements = [
            pdf.make_indirect(Dictionary(Type=Name.StructElem, S=Name.P, Pg=pdf.pages[0].obj, K=0))
            for _ in range(5000)
        ]
        pdf.Root.StructTreeRoot = Dictionary(Type=Name.StructTreeRoot, K=Array(elements))
        source = save(pdf, tmp_path / "stale.pdf")
        assert form_evidence(pdf) is not None
    assert observed(source).features.form_problem is None
    result = reorder(source, tmp_path)
    audit(result)
    assert (tmp_path / "out" / "COMPLETE").exists()


def undecodable(pdf, filter_name):
    image = pdf.make_stream(
        b"\xff\xd8\xff\xe0-not-decodable-\xff\xd9",
        Type=Name.XObject,
        Subtype=Name.Image,
        Width=1,
        Height=1,
        ColorSpace=Name.DeviceGray,
        BitsPerComponent=8,
        Filter=Name(filter_name),
    )
    icon = appearance(pdf, b"q /Im0 Do Q")
    icon.Resources = Dictionary(XObject=Dictionary(Im0=image))
    return icon, image


@pytest.mark.parametrize(
    "filter_name", ["/DCTDecode", "/JBIG2Decode", "/JPXDecode", "/CCITTFaxDecode"]
)
def test_undecodable_images_in_appearances_icons_and_resources(tmp_path, filter_name):
    with blank(2) as pdf:
        icon, image = undecodable(pdf, filter_name)
        marked, _ = undecodable(pdf, filter_name)
        first = widget(
            pdf, 1, T=String("pic"), FT=Name.Btn, Ff=65536, AP=Dictionary(N=icon),
            MK=Dictionary(I=marked),
        )  # fmt: skip
        attach(
            pdf,
            first,
            widget(pdf, 2, T=String("two"), FT=Name.Tx),
            DR=Dictionary(XObject=Dictionary(Logo=image)),
        )
        source = save(pdf, tmp_path / "images.pdf")
    original = observed(source)
    assert original.features.form_problem is None and original.form_digest is not None
    result = reorder(source, tmp_path)  # Apply verifies the output form digest
    assert observed(result).form_digest is not None
    with pikepdf.open(result) as pdf:
        logo = pdf.Root.AcroForm.DR.XObject.Logo
        assert logo.read_raw_bytes().startswith(b"\xff\xd8\xff\xe0-not-decodable")


def test_a_changed_undecodable_image_changes_the_digest(tmp_path):
    digests = []
    for payload in (b"one", b"two"):
        with blank(1) as pdf:
            image = pdf.make_stream(
                payload, Type=Name.XObject, Subtype=Name.Image, Filter=Name.DCTDecode
            )
            icon = appearance(pdf, b"q /Im0 Do Q")
            icon.Resources = Dictionary(XObject=Dictionary(Im0=image))
            attach(pdf, widget(pdf, 1, T=String("p"), FT=Name.Tx, AP=Dictionary(N=icon)))
            digests.append(form_digest(form_evidence(pdf)))
    assert None not in digests and digests[0] != digests[1]


def test_options_are_not_inherited_but_an_ancestors_are_kept(tmp_path):
    options = Array([String("alpha"), String("beta")])
    with blank(2) as pdf:
        inner = widget(pdf, 1, T=String("leaf"), V=String("alpha"))
        outer = field(pdf, "group", inner, FT=Name.Ch, Opt=options)
        own = widget(pdf, 2, T=String("own"), FT=Name.Ch, Opt=Array([String("x")]))
        attach(pdf, outer, own)
        evidence = form_evidence(pdf)
        source = save(pdf, tmp_path / "options.pdf")
    leaf, with_options = evidence.fields
    assert leaf.options_digest is None and leaf.extra_digest is not None
    assert with_options.options_digest is not None
    result = reorder(source, tmp_path)
    with pikepdf.open(result) as pdf:
        group = pdf.Root.AcroForm.Fields[0]
        assert [str(o) for o in group.Opt] == ["alpha", "beta"]
        assert "/Opt" not in group.Kids[0]
        assert [str(o) for o in pdf.Root.AcroForm.Fields[1].Opt] == ["x"]
    assert removed(tmp_path / "out") == set()
