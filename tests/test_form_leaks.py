"""Third review round: whole-file stray search, plain field values, action pruning, names."""

import re

import pikepdf
import pytest
from pikepdf import Array, Dictionary, Name, String

from iceshelf_capture import limits
from iceshelf_capture.errors import CaptureError, IsolationError
from iceshelf_capture.execution import apply_plan
from iceshelf_capture.feature_verification import verify_output
from iceshelf_capture.native_form import form_evidence
from iceshelf_capture.native_form_strays import form_strays
from iceshelf_capture.native_form_write import _plain
from iceshelf_capture.planning import create_plan
from iceshelf_capture.worker_protocol import InventoryResult
from iceshelf_capture.worker_runner import inventory_snapshot_result
from tests.form_helpers import attach, blank, field, save, widget
from tests.form_helpers import link as goto_link
from tests.form_output_checks import audit, removed
from tests.test_form_acceptance import observed
from tests.test_form_stale import apply_order, composed, link, reset_form, two_fields, verified  # noqa: F401

SECRET = "SecretFieldValue"


def leaking(variant, path):
    pdf = blank(2)
    first = field(pdf, "A", widget(pdf, 1), FT=Name.Tx, V=String("kept"))
    second = field(pdf, "B", widget(pdf, 2), FT=Name.Tx, V=String(SECRET))
    attach(pdf, first, second)
    page = pdf.pages[0].obj
    stream = pdf.make_stream(
        b"", Type=Name.XObject, Subtype=Name.Form, BBox=Array([0, 0, 1, 1]), Leak=second
    )
    if variant == "properties":
        page.Resources = Dictionary(Properties=Dictionary(MC0=Dictionary(Leak=second)))
    elif variant == "xobject":
        page.Resources = Dictionary(XObject=Dictionary(X0=stream))
    elif variant == "annotation_appearance":
        square = Dictionary(
            Type=Name.Annot, Subtype=Name.Square, Rect=Array([0, 0, 5, 5]), AP=Dictionary(N=stream)
        )
        page.Annots.append(pdf.make_indirect(square))
    with pdf:
        return save(pdf, path)


@pytest.mark.parametrize("variant", ["properties", "xobject", "annotation_appearance"])
def test_a_field_reachable_through_resources_or_streams_is_never_published(tmp_path, variant):
    source = leaking(variant, tmp_path / "leak.pdf")
    with pytest.raises(IsolationError, match="OUTPUT_INVALID"):
        apply_plan(
            create_plan(source, order=(1,), exclusions=((2, "gone"),)), source, tmp_path / "o"
        )
    assert not (tmp_path / "o" / "COMPLETE").exists()
    # With the second page kept the field is not stale, but still not where a form belongs.
    plain = leaking("none", tmp_path / "plain.pdf")
    apply_plan(create_plan(plain, order=(1,), exclusions=((2, "gone"),)), plain, tmp_path / "ok")
    assert SECRET.encode() not in (tmp_path / "ok" / "result.pdf").read_bytes()


def with_unreachable_object(path, body: bytes, target):
    """Append an incremental update that adds an object nothing references."""
    data = path.read_bytes()
    previous = int(re.findall(rb"startxref\s+(\d+)", data)[-1])
    with pikepdf.open(path) as pdf:
        size, root = int(pdf.trailer.Size), pdf.trailer.Root.objgen[0]
    update = data + b"\n%d 0 obj\n" % size + body + b"\nendobj\n"
    offset = len(update)
    update += (
        b"xref\n%d 1\n%010d 00000 n \n" % (size, len(data) + 1)
        + b"trailer\n<< /Size %d /Root %d 0 R /Prev %d >>\n" % (size + 1, root, previous)
        + b"startxref\n%d\n%%%%EOF\n" % offset
    )
    target.write_bytes(update)
    return target


def test_an_unreachable_stray_field_in_the_file_is_found(composed):  # noqa: F811
    original, result, tmp_path = composed
    stale = with_unreachable_object(result, b"<< /FT /Tx /T (Ghost) /V (x) >>", tmp_path / "u.pdf")
    with pikepdf.open(stale) as pdf:
        assert form_strays(pdf) is True
    checked = inventory_snapshot_result(
        stale.read_bytes(), mode=limits.DEFAULT_MODE, operation="verify"
    )
    with pytest.raises(IsolationError, match="OUTPUT_INVALID"):
        verify_output(checked, [original], ((0, 2), (0, 1)), rewrite_only=False)
    page = b"<< /Type /Page /MediaBox [0 0 1 1] >>"
    orphan = with_unreachable_object(result, page, tmp_path / "p.pdf")
    with pikepdf.open(orphan) as pdf:
        assert form_strays(pdf) is True
    clean = with_unreachable_object(result, b"<< /Harmless true >>", tmp_path / "h.pdf")
    with pikepdf.open(clean) as pdf:
        assert form_strays(pdf) is False


def test_a_moderately_large_legitimate_output_has_no_strays(tmp_path):
    pdf = blank(150)
    for number in range(1, 151):
        for offset in (1, 2, 3):
            goto_link(pdf, number, (number + offset - 1) % 150 + 1)
    with pdf.open_outline() as outline:
        for number in range(1, 151):
            outline.root.append(pikepdf.OutlineItem(f"Page {number}", number - 1))
    first = field(pdf, "A", widget(pdf, 150), FT=Name.Tx, V=String("x"))
    attach(pdf, first)
    with pdf:
        source = save(pdf, tmp_path / "large.pdf")
    result = apply_order(source, tmp_path, tuple(range(150, 0, -1)))
    audit(result)
    with pikepdf.open(result) as out:
        assert form_strays(out) is False and len(out.pages) == 150


def two_page_form(**field_entries):
    pdf = blank(2)
    first = field(pdf, "A", widget(pdf, 1), FT=Name.Tx, V=String("v"), **field_entries)
    attach(pdf, first, field(pdf, "B", widget(pdf, 2), FT=Name.Tx))
    return pdf


def saved(pdf, path):
    with pdf:
        return save(pdf, path)


def test_a_field_key_pointing_at_page_content_is_rejected_at_plan_creation(tmp_path):
    pdf = two_page_form()
    pdf.Root.AcroForm.Fields[0].Leak = pdf.pages[1].Contents
    source = saved(pdf, tmp_path / "unknown.pdf")
    with pytest.raises(CaptureError, match=r"form fields \(malformed"):
        create_plan(source, order=(2, 1))


@pytest.mark.parametrize(
    "build",
    [
        lambda pdf, node: node.__setitem__("/V", pdf.make_stream(b"rich")),
        lambda pdf, node: node.__setitem__("/Lock", Dictionary(Action=Name.All)),
        lambda pdf, node: node.__setitem__("/Foo", Array([Array([Array([Array([Array([1])])])])])),
        lambda pdf, node: node.__setitem__("/Foo", Array([Dictionary(A=1)])),
    ],
    ids=["stream-value", "dictionary-key", "too-deep", "dictionary-in-array"],
)
def test_non_plain_field_values_are_a_form_problem(tmp_path, build):
    pdf = two_page_form()
    build(pdf, pdf.Root.AcroForm.Fields[0])
    source = saved(pdf, tmp_path / "bad.pdf")
    with pytest.raises(CaptureError, match=r"form fields \(malformed"):
        create_plan(source, order=(2, 1))
    assert observed(source).form is None or observed(source).features.form_problem


def test_a_merged_field_key_must_be_plain_too(tmp_path):
    pdf = blank(1)
    attach(pdf, widget(pdf, 1, T=String("m"), FT=Name.Tx, RV=pdf.make_stream(b"x")))
    source = saved(pdf, tmp_path / "merged.pdf")
    with pytest.raises(CaptureError, match=r"form fields \(malformed"):
        create_plan(source, order=(1,))


def test_plain_keys_and_options_are_copied_by_value(tmp_path):
    pdf = blank(2)
    options = pdf.make_indirect(Array([String("alpha"), Array([String("b"), String("B")])]))
    mystery = Array([1, 2.5, True, String("s"), Name.N, Array([Name.M])])
    group = field(
        pdf,
        "G",
        widget(pdf, 1, T=String("leaf")),
        FT=Name.Ch,
        Mystery=pdf.make_indirect(mystery),
    )
    chooser = widget(pdf, 2, T=String("pick"), FT=Name.Ch, Opt=options, V=String("alpha"))
    attach(pdf, group, chooser)
    source = saved(pdf, tmp_path / "plain.pdf")
    result = apply_order(source, tmp_path, (2, 1))
    with pikepdf.open(result) as out:
        ancestor, pick = out.Root.AcroForm.Fields
        assert not ancestor.Mystery.is_indirect and len(ancestor.Mystery) == 6
        assert ancestor.Mystery[1] == pikepdf.Object.parse(b"2.5") and ancestor.Mystery[2] is True
        assert str(ancestor.Mystery[3]) == "s" and ancestor.Mystery[5][0] == Name.M
        assert not pick.Opt.is_indirect and [str(o) for o in pick.Opt[1]] == ["b", "B"]
    assert removed(tmp_path / "out") == set()


def test_the_writer_copies_only_plain_values():
    for value in (Dictionary(A=1), pikepdf.Pdf.new().make_stream(b"x")):
        with pytest.raises(IsolationError, match="OUTPUT_INVALID"):
            _plain(value)
    assert _plain(Array([1, Array([String("x")])]))[1][0] == String("x")


def test_a_verification_response_without_the_stray_flag_fails_closed(composed):  # noqa: F811
    original, result, tmp_path = composed
    checked = verified(result, tmp_path, lambda pdf: None)
    verify_output(checked, [original], ((0, 2), (0, 1)), rewrite_only=False)
    omitted = InventoryResult.model_validate(checked.model_dump(exclude={"form_strays"}))
    assert omitted.form_strays is None
    with pytest.raises(IsolationError, match="OUTPUT_INVALID"):
        verify_output(omitted, [original], ((0, 2), (0, 1)), rewrite_only=False)


def text_annotation(pdf, page, action):
    annotation = pdf.make_indirect(
        Dictionary(Type=Name.Annot, Subtype=Name.Text, Rect=Array([0, 0, 5, 5]), A=action)
    )
    target = pdf.pages[page - 1].obj
    if "/Annots" not in target:
        target.Annots = Array()
    target.Annots.append(annotation)
    return annotation


def uri(text="https://example.invalid/", **entries):
    return Dictionary(S=Name.URI, URI=String(text), **entries)


def test_a_non_form_next_cycle_survives_pruning_on_a_stripped_page(tmp_path):
    pdf, first, second = two_fields()
    cyclic = pdf.make_indirect(uri())
    cyclic.Next = cyclic
    text_annotation(pdf, 1, cyclic)
    link(pdf, 1, A=Dictionary(S=Name.ResetForm, Fields=Array([first])))  # strips page 1
    source = saved(pdf, tmp_path / "cycle.pdf")
    result = apply_order(source, tmp_path, (2, 1))
    audit(result)
    with pikepdf.open(result) as out:
        (annotation,) = [a for a in out.pages[1].Annots if a.Subtype == Name.Text]
        assert annotation.A.S == Name.URI and annotation.A.Next.objgen == annotation.A.objgen
    assert ("form_actions", 0, "result.pdf") in removed(tmp_path / "out")


def long_chain(length=40):
    chain = uri(str(length))
    for number in range(length - 1, 0, -1):
        chain = uri(str(number), Next=chain)
    return chain


def test_a_chain_beyond_the_bounds_is_dropped_whole_on_a_stripped_page(tmp_path):
    pdf, first, second = two_fields()
    text_annotation(pdf, 1, long_chain())
    pdf.pages[0].obj.AA = Dictionary(O=long_chain(), C=uri())
    source = saved(pdf, tmp_path / "long.pdf")
    original = observed(source)
    assert original.form.page_actions == (1,)
    result = apply_order(source, tmp_path, (2, 1))
    audit(result)
    with pikepdf.open(result) as out:
        (annotation,) = [a for a in out.pages[1].Annots if a.Subtype == Name.Text]
        assert "/A" not in annotation
        assert list(out.pages[1].obj.AA.keys()) == ["/C"]  # the short trigger is kept
    assert ("form_actions", 0, "result.pdf") in removed(tmp_path / "out")


def test_a_chain_beyond_the_bounds_stays_when_the_output_has_no_form(tmp_path):
    pdf = blank(2)
    text_annotation(pdf, 1, long_chain())
    source = saved(pdf, tmp_path / "plain-long.pdf")
    result = apply_order(source, tmp_path, (2, 1))
    assert observed(source).form.page_actions == (1,)
    assert observed(result).form.page_actions == (2,)  # the same untouched chain, moved
    with pikepdf.open(result) as out:
        (annotation,) = out.pages[1].Annots
        assert annotation.A.Next is not None
    assert removed(tmp_path / "out") == set()


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"\xfe\xff",
        b"\xfe\xff\x00A\x00",
        b"\xfe\xff\x00A\xd8\x00\x00B",
        b"\xfe\xff\xd8\x00",
        b"A\x9fB",
    ],
    ids=["empty", "bom-only", "odd-length", "lone-surrogate", "lone-surrogate-only", "undefined"],
)
def test_unreliable_partial_names_are_a_form_problem(tmp_path, raw):
    with blank(1) as pdf:
        attach(pdf, widget(pdf, 1, T=String(raw), FT=Name.Tx))
        assert form_evidence(pdf) is None
        source = save(pdf, tmp_path / "name.pdf")
    with pytest.raises(CaptureError, match=r"form fields \(malformed"):
        create_plan(source, order=(1,))


def test_a_valid_non_ascii_name_in_either_encoding_is_kept(tmp_path):
    with blank(1) as pdf:
        attach(pdf, widget(pdf, 1, T=String("Größe 😀"), FT=Name.Tx))
        assert form_evidence(pdf) is not None
