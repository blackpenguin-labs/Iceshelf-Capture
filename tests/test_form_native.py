"""Bounded AcroForm evidence extraction, digests, and fail-closed problem cases."""

import hashlib
import json
import zlib

import pikepdf
import pytest
from pikepdf import Array, Dictionary, Name, String

from iceshelf_capture.models_form import FormEvidence, form_digest
from iceshelf_capture.native_form import form_evidence
from iceshelf_capture.native_ops import inventory
from iceshelf_capture.worker_runner import inventory_snapshot_result
from tests.form_helpers import (
    SECRET_NAME,
    SECRET_VALUE,
    appearance,
    attach,
    blank,
    field,
    key,
    link,
    sample_form,
    save,
    widget,
)


def by_name(evidence, name):
    return next(f for f in evidence.fields if f.path[-1] == key(name))


def test_plain_document_has_default_evidence():
    with blank() as pdf:
        assert form_evidence(pdf) == FormEvidence()
    assert (
        form_digest(FormEvidence())
        == hashlib.sha256(
            json.dumps(
                FormEvidence().model_dump(mode="json"), sort_keys=True, separators=(",", ":")
            )
            .encode()
            .strip()
        ).hexdigest()
    )


def test_sample_form_evidence():
    with sample_form(blank()) as pdf:
        evidence = form_evidence(pdf)
    assert [f.path[-1] for f in evidence.fields] == [
        key(n) for n in (SECRET_NAME, "Agree", "Choice", "Pick", "Ghost")
    ]
    text, check, radio, choice, ghost = evidence.fields
    assert (text.field_type, text.flags, text.max_length) == ("Tx", 4096, 40)
    assert text.value_digest != text.default_digest is None or text.value_digest
    # The link at position 0 of page 1 does not count: positions are among widgets.
    assert [(w.page, w.position) for w in text.widgets] == [(1, 0)]
    assert [(w.page, w.position) for w in check.widgets] == [(1, 1)]
    assert check.widgets[0].state_digest and check.widgets[0].characteristics_digest
    assert [(w.page, w.position) for w in radio.widgets] == [(1, 2), (2, 0)]
    assert radio.flags == 49152 and radio.path == (key("Choice"),)
    assert choice.options_digest and choice.quadding == 1
    assert (ghost.widgets, ghost.value_digest is not None) == ((), True)
    # The AcroForm-level /DA is the effective default of every field without its own.
    assert len({f.appearance_string_digest for f in evidence.fields}) == 1
    assert evidence.resources[0].category == "/Font" and evidence.resources[0].name == "/Helv"
    assert (evidence.need_appearances, evidence.calculation_order) == (False, False)


def test_no_clear_text_names_or_values():
    with sample_form(blank()) as pdf:
        evidence = form_evidence(pdf)
    text = evidence.model_dump_json()
    for secret in (SECRET_NAME, SECRET_VALUE, "alpha", "Beta", "Agree", "Ghost", "hidden"):
        assert secret not in text


def test_inheritance_from_non_terminal_parent_and_form_defaults():
    with blank() as pdf:
        leaf = widget(pdf, 1, T=String("leaf"))
        parent = field(
            pdf, "parent", leaf, FT=Name.Tx, DA=String("/F 9 Tf"), Ff=8192, V=String("v"), Q=2
        )
        plain = widget(pdf, 2, T=String("plain"), FT=Name.Tx)
        attach(pdf, parent, plain, DA=String("/Helv 0 Tf"), Q=1, NeedAppearances=True)
        evidence = form_evidence(pdf)
    inherited, defaulted = evidence.fields
    assert inherited.path == (key("parent"), key("leaf"))
    assert (inherited.field_type, inherited.flags, inherited.quadding) == ("Tx", 8192, 2)
    assert inherited.value_digest and inherited.widgets[0].page == 1
    assert (defaulted.quadding, defaulted.flags) == (1, 0)
    assert inherited.appearance_string_digest != defaulted.appearance_string_digest
    assert evidence.need_appearances is True


def test_two_widgets_on_different_pages_keep_kid_order():
    with blank() as pdf:
        later, earlier = widget(pdf, 2), widget(pdf, 1)
        attach(pdf, field(pdf, "twin", later, earlier, FT=Name.Tx))
        (twin,) = form_evidence(pdf).fields
    assert [w.page for w in twin.widgets] == [2, 1]


def test_widget_actions_goto_and_field_actions():
    with blank() as pdf:
        pdf.Root.Dests = Dictionary(Target=Array([pdf.pages[2].obj, Name.Fit]))
        js = widget(
            pdf, 1, T=String("js"), FT=Name.Tx, A=Dictionary(S=Name.JavaScript, JS=String("x"))
        )
        uri = widget(pdf, 1, T=String("uri"), FT=Name.Tx, A=Dictionary(S=Name.URI, URI=String("u")))
        goto = widget(
            pdf,
            1,
            T=String("goto"),
            FT=Name.Tx,
            A=Dictionary(S=Name.GoTo, D=Array([pdf.pages[1].obj, Name.Fit])),
        )
        named = widget(
            pdf, 2, T=String("named"), FT=Name.Tx, A=Dictionary(S=Name.GoTo, D=Name.Target)
        )
        chained = widget(
            pdf,
            2,
            T=String("chain"),
            FT=Name.Tx,
            A=Dictionary(
                S=Name.GoTo,
                D=Array([pdf.pages[1].obj, Name.Fit]),
                Next=Dictionary(S=Name.URI, URI=String("u")),
            ),
        )
        area = widget(pdf, 3, T=String("aa"), FT=Name.Tx, AA=Dictionary(E=Dictionary(S=Name.URI)))
        parented = widget(pdf, 3, rect=(0, 0, 9, 9))
        attach(
            pdf,
            js,
            uri,
            goto,
            named,
            chained,
            area,
            field(pdf, "group", parented, FT=Name.Tx, AA=Dictionary(K=Dictionary(S=Name.URI))),
            CO=Array([js]),
        )
        evidence = form_evidence(pdf)
    flags = {
        f.path[-1]: (f.widgets[0].goto, f.widgets[0].actions, f.actions) for f in evidence.fields
    }
    assert flags[key("js")] == (None, True, False)
    assert flags[key("uri")] == (None, True, False)
    assert flags[key("goto")] == (2, False, False)
    assert flags[key("named")] == (3, False, False)
    assert flags[key("chain")] == (None, True, False)
    assert flags[key("aa")] == (None, True, False)
    assert flags[key("group")] == (None, False, True)
    assert evidence.calculation_order is True


def test_digests_are_stable_across_numbering_and_follow_values():
    with sample_form(blank()) as plain, sample_form(blank(junk=17)) as shifted:
        assert plain.Root.AcroForm.Fields[0].objgen != shifted.Root.AcroForm.Fields[0].objgen
        first, second = form_evidence(plain), form_evidence(shifted)
        assert first == second and form_digest(first) == form_digest(second)
        shifted.Root.AcroForm.Fields[0].V = String("other")
        assert form_digest(form_evidence(shifted)) != form_digest(first)
    with sample_form(blank()) as changed:
        changed.Root.AcroForm.Fields[1].AP.N.Yes.write(b"2 g")
        assert form_digest(form_evidence(changed)) != form_digest(first)


def test_digest_ignores_stream_encoding():
    with sample_form(blank()) as encoded, sample_form(blank()) as raw:
        raw_stream = raw.Root.AcroForm.Fields[1].AP.N.Yes
        encoded_stream = encoded.Root.AcroForm.Fields[1].AP.N.Yes
        encoded_stream.write(zlib.compress(raw_stream.read_bytes()), filter=Name.FlateDecode)
        assert encoded_stream.get("/Filter") == Name.FlateDecode
        assert form_digest(form_evidence(encoded)) == form_digest(form_evidence(raw))


def test_evidence_round_trips_and_worker_result_carries_it(tmp_path):
    path = save(sample_form(blank()), tmp_path / "form.pdf")
    expected = form_digest(form_evidence(pikepdf.open(path)))
    result = inventory_snapshot_result(path.read_bytes(), mode="limits-only")
    assert FormEvidence.model_validate_json(result.form.model_dump_json()) == result.form
    assert result.form_digest == expected and result.features.form_problem is None
    assert result.features.schema_version == "features/4" and result.features.acroform
    checked = inventory(str(path), verify_limit=1024 * 1024)
    assert checked.form is None and checked.form_digest == expected


def tree(pdf, levels):
    """A chain of nested fields whose only terminal field is typed."""
    node = field(pdf, "leaf", FT=Name.Tx)
    for level in range(levels - 1):
        node = field(pdf, f"n{level}", node)
    return node


def many_widgets(pdf):
    attach(pdf, *[widget(pdf, 1, T=String(f"w{k}"), FT=Name.Tx) for k in range(4097)])


def cyclic(pdf):
    node = field(pdf, "loop", FT=Name.Tx)
    node.Kids = Array([field(pdf, "inner", node)])
    attach(pdf, node)


def mixed(pdf):
    child = field(pdf, "child", FT=Name.Tx)
    attach(pdf, field(pdf, "root", child, widget(pdf, 1), FT=Name.Tx))


def duplicate(pdf):
    attach(pdf, field(pdf, "same", FT=Name.Tx), field(pdf, "same", FT=Name.Tx))


def orphan(pdf):
    attach(pdf, widget(pdf, 1, T=String("kept"), FT=Name.Tx))
    widget(pdf, 1, T=String("lost"), FT=Name.Tx)


def twice(pdf):
    annotation = widget(pdf, 1, T=String("twice"), FT=Name.Tx)
    pdf.pages[1].obj.Annots = Array([annotation])
    attach(pdf, annotation)


def wrong_parent_page(pdf):
    attach(pdf, widget(pdf, 1, T=String("moved"), FT=Name.Tx, P=pdf.pages[1].obj))


def off_page(pdf):
    annotation = widget(pdf, 1, T=String("floating"), FT=Name.Tx)
    pdf.pages[0].obj.Annots = Array()
    attach(pdf, annotation)


def nameless(pdf):
    attach(pdf, widget(pdf, 1, FT=Name.Tx))


def typeless(pdf):
    attach(pdf, widget(pdf, 1, T=String("typeless")))


def direct_widget(pdf):
    pdf.pages[0].obj.Annots = Array([Dictionary(Subtype=Name.Widget, Rect=Array([0, 0, 1, 1]))])
    attach(pdf, field(pdf, "ghost", FT=Name.Tx))


def stray_parent(pdf):
    kid = widget(pdf, 1)
    attach(pdf, field(pdf, "stray", kid, FT=Name.Tx))
    kid.Parent = field(pdf, "other", FT=Name.Tx)


def widgets_without_form(pdf):
    widget(pdf, 1, T=String("bare"), FT=Name.Tx)


def bad_appearances(pdf):
    attach(pdf, widget(pdf, 1, T=String("bad"), FT=Name.Tx), NeedAppearances=String("yes"))


def page_in_appearance(pdf):
    stream = appearance(pdf)
    stream.Page = pdf.pages[0].obj
    stream.Resources = Dictionary(XObject=Dictionary(Self=Dictionary(Type=Name.Page)))
    attach(pdf, widget(pdf, 1, T=String("p"), FT=Name.Tx, AP=Dictionary(N=stream)))


def unnamed_root(pdf):
    attach(pdf, field(pdf, None, widget(pdf, 1, T=String("kid"), FT=Name.Tx), FT=Name.Tx))


PROBLEMS = [
    unnamed_root,
    lambda pdf: attach(pdf, tree(pdf, 34)),
    lambda pdf: attach(pdf, *[field(pdf, f"f{k}", FT=Name.Tx) for k in range(4097)]),
    many_widgets,
    cyclic,
    mixed,
    duplicate,
    orphan,
    twice,
    wrong_parent_page,
    off_page,
    nameless,
    typeless,
    direct_widget,
    stray_parent,
    widgets_without_form,
    bad_appearances,
    page_in_appearance,
]


@pytest.mark.filterwarnings("ignore:This document has:UserWarning")
@pytest.mark.parametrize("build", PROBLEMS)
def test_problems_are_none_and_marked_in_features(tmp_path, build):
    with blank() as pdf:
        link(pdf, 1, 2)
        build(pdf)
        assert form_evidence(pdf) is None
        path = save(pdf, tmp_path / "bad.pdf")
    result = inventory_snapshot_result(path.read_bytes(), mode="limits-only")
    assert result.form is None and result.form_digest is None
    assert result.features.form_problem == "invalid_or_unbounded"


def test_bounds_admit_the_limit():
    with blank() as pdf:
        attach(pdf, *[field(pdf, f"f{k}", FT=Name.Tx) for k in range(4096)])
        assert len(form_evidence(pdf).fields) == 4096
    with blank() as pdf:
        attach(pdf, tree(pdf, 33))
        assert len(form_evidence(pdf).fields) == 1
    with blank() as pdf:
        attach(pdf, *[widget(pdf, 1, T=String(f"w{k}"), FT=Name.Tx) for k in range(4096)])
        assert len(form_evidence(pdf).fields) == 4096


def test_extra_digest_covers_field_keys_not_annotation_keys():
    with blank() as pdf:
        plain = widget(pdf, 1, T=String("plain"), FT=Name.Tx)
        tipped = widget(pdf, 1, T=String("tipped"), FT=Name.Tx, TU=String("tip"), Mystery=Name.A)
        leaf = widget(pdf, 2, T=String("leaf"), FT=Name.Tx)
        parent = field(pdf, "parent", leaf, TM=String("m"))
        separate = field(pdf, "separate", widget(pdf, 2), FT=Name.Tx, TU=String("t"), Odd=Name.B)
        attach(pdf, plain, tipped, parent, separate)
        before = {f.path[-1]: f.extra_digest for f in form_evidence(pdf).fields}
        # Merged fields count known field keys only; an unknown key is annotation data.
        tipped.Mystery = Name.C
        plain.TU = String("new")
        separate.Odd = Name.C
        after = {f.path[-1]: f.extra_digest for f in form_evidence(pdf).fields}
    assert before[key("plain")] is None and after[key("plain")] is not None
    assert before[key("tipped")] == after[key("tipped")] is not None
    assert before[key("leaf")] is not None  # the ancestor's /TM
    assert before[key("separate")] != after[key("separate")]
