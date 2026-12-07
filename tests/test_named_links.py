"""Named-destination link evidence and child-side rewrite (#19b.1)."""

from decimal import Decimal

import pikepdf
from pikepdf import Array, Dictionary, Name, String

from iceshelf_capture.native_feature_cleanup import compose_pages
from iceshelf_capture.native_features import (
    MAX_GRAPH_NODES,
    _action_children,
    _dict,
    _walk,
)
from iceshelf_capture.native_outline import destination_resolver
from iceshelf_capture.native_pdf_details import (
    destinations,
    link_targets,
    page_details,
    page_index,
)


def blank_pdf(pages=3):
    pdf = pikepdf.new()
    for _ in range(pages):
        pdf.add_blank_page()
    return pdf


def add_legacy_dests(pdf, entries):
    """entries are (name, 1-based target page, tail) triples in /Root /Dests."""
    dests = Dictionary()
    for name, target, tail in entries:
        dests[f"/{name}"] = Array([pdf.pages[target - 1].obj, *tail])
    pdf.Root.Dests = dests


def add_name_tree(pdf, entries):
    """entries are (name, 1-based target page, tail) triples in one leaf node."""
    pairs = []
    for name, target, tail in entries:
        pairs += [String(name), Array([pdf.pages[target - 1].obj, *tail])]
    leaf = pdf.make_indirect(Dictionary(Names=Array(pairs)))
    pdf.Root.Names = Dictionary(Dests=Dictionary(Kids=Array([leaf])))


def link(dest=None, action=None):
    annotation = Dictionary(Subtype=Name.Link, Rect=Array([0, 0, 20, 20]))
    if dest is not None:
        annotation.Dest = dest
    if action is not None:
        annotation.A = action
    return annotation


def goto(value):
    return Dictionary(S=Name.GoTo, D=value)


def chain(value):
    return Dictionary(S=Name.URI, URI=String("https://example.test"), Next=goto(value))


def compose(tmp_path, pdfs, mappings, name="result.pdf"):
    """Compose in memory, save the derivative, and return (path, removals)."""
    derivative = pikepdf.new()
    try:
        removed = compose_pages(derivative, pdfs, mappings, name)
        path = tmp_path / name
        derivative.save(path)
    finally:
        derivative.close()
    return path, removed


def destination_values(annotation):
    """Every /Dest and GoTo /D value of one annotation, in evidence order."""
    values = [annotation.get("/Dest")]
    for action in _walk(annotation.get("/A"), _action_children):
        action = _dict(action)
        if action.get("/S") == pikepdf.Name.GoTo:
            values.append(action.get("/D"))
    return values


def assert_only_explicit(pdf):
    """No Link annotation in the derivative keeps a Name/String destination."""
    for page in pdf.pages:
        for raw in page.obj.get("/Annots", ()):
            annotation = _dict(raw)
            if annotation.get("/Subtype") != pikepdf.Name.Link:
                continue
            for value in destination_values(annotation):
                assert value is None or isinstance(value, pikepdf.Array)


def test_page_details_resolves_named_destinations():
    with pikepdf.Pdf.new() as pdf:
        for _ in range(3):
            pdf.add_blank_page()
        add_legacy_dests(pdf, [("legacy", 2, (Name.Fit,))])
        add_name_tree(pdf, [("tree", 3, (Name.XYZ, 10, 20, 0))])
        pdf.pages[0].obj.Annots = Array(
            [
                link(dest=Name("/legacy")),
                link(action=goto(String("tree"))),
                link(dest=Array([pdf.pages[1].obj, Name.Fit])),
                link(dest=Name("/missing")),
            ]
        )
        links, struct_pages, dead_pages = page_details(pdf)
    assert links == (((2,), (3,), (2,), (None,)), (), ())
    assert struct_pages == ()
    assert dead_pages == (1,)


def test_goto_chain_named_destination_is_resolved():
    with pikepdf.Pdf.new() as pdf:
        for _ in range(3):
            pdf.add_blank_page()
        add_name_tree(pdf, [("tree", 3, (Name.Fit,))])
        pdf.pages[0].obj.Annots = Array([link(action=chain(String("tree")))])
        links, _, dead_pages = page_details(pdf)
    assert links == (((3,),), (), ())
    assert dead_pages == ()


def test_without_a_resolver_named_links_stay_skipped():
    with pikepdf.Pdf.new() as pdf:
        for _ in range(2):
            pdf.add_blank_page()
        add_legacy_dests(pdf, [("legacy", 2, (Name.Fit,))])
        annotation = link(dest=Name("/legacy"))
        pdf.pages[0].obj.Annots = Array([annotation])
        indices = page_index(pdf)
        assert tuple(destinations(annotation)) == ()
        assert link_targets(annotation, indices) == ()
        resolve = destination_resolver(pdf)
        assert link_targets(annotation, indices, resolve) == (2,)


def test_unresolvable_name_is_a_dead_target():
    with pikepdf.Pdf.new() as pdf:
        for _ in range(2):
            pdf.add_blank_page()
        annotation = link(dest=Name("/missing"))
        pdf.pages[0].obj.Annots = Array([annotation])
        indices = page_index(pdf)
        resolve = destination_resolver(pdf)
        assert link_targets(annotation, indices, resolve) == (None,)
        links, _, dead_pages = page_details(pdf)
    assert links == (((None,),), ())
    assert dead_pages == (1,)


def test_oversized_name_tree_makes_named_lookups_dead():
    with pikepdf.Pdf.new() as pdf:
        for _ in range(2):
            pdf.add_blank_page()
        pdf.Root.Names = Dictionary(
            Dests=Dictionary(Kids=Array([Dictionary() for _ in range(MAX_GRAPH_NODES + 1)]))
        )
        pdf.pages[0].obj.Annots = Array([link(dest=Name("/anything"))])
        links, _, dead_pages = page_details(pdf)
    assert links == (((None,),), ())
    assert dead_pages == (1,)


def test_deep_action_chain_stays_bounded():
    with pikepdf.Pdf.new() as pdf:
        for _ in range(2):
            pdf.add_blank_page()
        action = goto(Array([pdf.pages[1].obj, Name.Fit]))
        for _ in range(40):
            action = Dictionary(S=Name.URI, URI=String("https://example.test"), Next=action)
        annotation = link(action=action)
        pdf.pages[0].obj.Annots = Array([annotation])
        assert link_targets(annotation, page_index(pdf), destination_resolver(pdf)) == (None,)


def test_reorder_remaps_named_link_targets(tmp_path):
    with pikepdf.Pdf.new() as pdf:
        for _ in range(3):
            pdf.add_blank_page()
        add_legacy_dests(pdf, [("legacy", 3, (Name.Fit,))])
        add_name_tree(pdf, [("tree", 2, (Name.XYZ, 10, 20, 0))])
        pdf.pages[0].obj.Annots = Array(
            [link(dest=Name("/legacy")), link(action=goto(String("tree")))]
        )
        path, removed = compose(tmp_path, [pdf], [(0, 2, 0), (0, 1, 0), (0, 3, 0)])
        assert isinstance(pdf.pages[0].obj.Annots[0].Dest, pikepdf.Name)
    assert removed == ()
    with pikepdf.open(path) as out:
        assert_only_explicit(out)
        links, _, dead_pages = page_details(out)
        assert links == ((), ((3,), (1,)), ())
        assert dead_pages == ()
        first, second = out.pages[1].obj.Annots
        assert first.Dest[0].objgen == out.pages[2].obj.objgen
        assert [first.Dest[i] for i in range(1, len(first.Dest))] == [Name.Fit]
        assert second.A.S == Name.GoTo
        assert second.A.D[0].objgen == out.pages[0].obj.objgen
        assert [second.A.D[i] for i in range(1, len(second.A.D))] == [Name.XYZ, 10, 20, 0]


def test_excluded_target_page_removes_the_named_link(tmp_path):
    with pikepdf.Pdf.new() as pdf:
        for _ in range(3):
            pdf.add_blank_page()
        add_legacy_dests(pdf, [("legacy", 3, (Name.Fit,))])
        pdf.pages[0].obj.Annots = Array([link(dest=Name("/legacy"))])
        path, removed = compose(tmp_path, [pdf], [(0, 1, 0), (0, 2, 0)])
    assert [(r.feature, r.input_index, r.output_file, r.output_pages) for r in removed] == [
        ("dead_links", 0, "result.pdf", (1,))
    ]
    with pikepdf.open(path) as out:
        assert len(out.pages[0].obj.Annots) == 0
        links, _, dead_pages = page_details(out)
    assert links == ((), ())
    assert dead_pages == ()


def test_merge_targets_each_inputs_own_named_destination(tmp_path):
    with pikepdf.Pdf.new() as first, pikepdf.Pdf.new() as second:
        for pdf in (first, second):
            for _ in range(2):
                pdf.add_blank_page()
        add_legacy_dests(first, [("target", 2, (Name.Fit,))])
        add_legacy_dests(second, [("target", 1, (Name.Fit,))])
        first.pages[0].obj.Annots = Array([link(dest=Name("/target"))])
        second.pages[1].obj.Annots = Array([link(dest=Name("/target"))])
        path, removed = compose(
            tmp_path, [first, second], [(0, 1, 0), (0, 2, 0), (1, 1, 0), (1, 2, 0)]
        )
    assert removed == ()
    with pikepdf.open(path) as out:
        assert_only_explicit(out)
        links, _, dead_pages = page_details(out)
    assert links == (((2,),), (), (), ((3,),))
    assert dead_pages == ()


def test_copied_page_rewrites_a_shared_annotation_once(tmp_path):
    with pikepdf.Pdf.new() as pdf:
        for _ in range(2):
            pdf.add_blank_page()
        add_legacy_dests(pdf, [("target", 2, (Name.XYZ, 10, 20, 0))])
        pdf.pages[0].obj.Annots = Array([pdf.make_indirect(link(dest=Name("/target")))])
        path, removed = compose(tmp_path, [pdf], [(0, 1, 0), (0, 1, 0), (0, 2, 0)])
    assert removed == ()
    with pikepdf.open(path) as out:
        assert_only_explicit(out)
        # pikepdf reuses the already imported annotation for the second copy.
        assert out.pages[0].obj.Annots[0].objgen == out.pages[1].obj.Annots[0].objgen
        for page in out.pages[:2]:
            dest = page.obj.Annots[0].Dest
            assert dest[0].objgen == out.pages[2].obj.objgen
            assert [dest[i] for i in range(1, len(dest))] == [Name.XYZ, 10, 20, 0]
        links, _, dead_pages = page_details(out)
    assert links == (((3,),), ((3,),), ())
    assert dead_pages == ()


def test_unresolvable_name_removes_the_link(tmp_path):
    with pikepdf.Pdf.new() as pdf:
        for _ in range(2):
            pdf.add_blank_page()
        pdf.pages[0].obj.Annots = Array([link(dest=Name("/missing"))])
        path, removed = compose(tmp_path, [pdf], [(0, 1, 0), (0, 2, 0)])
    assert [(r.feature, r.input_index, r.output_file, r.output_pages) for r in removed] == [
        ("dead_links", 0, "result.pdf", (1,))
    ]
    with pikepdf.open(path) as out:
        assert len(out.pages[0].obj.Annots) == 0
        links, _, dead_pages = page_details(out)
    assert links == ((), ())
    assert dead_pages == ()


def test_goto_chain_is_rewritten_with_fit_parameters(tmp_path):
    with pikepdf.Pdf.new() as pdf:
        for _ in range(3):
            pdf.add_blank_page()
        add_name_tree(pdf, [("tree", 3, (Name.XYZ, 10, 20, 0))])
        pdf.pages[0].obj.Annots = Array([link(action=chain(String("tree")))])
        path, removed = compose(tmp_path, [pdf], [(0, 1, 0), (0, 2, 0), (0, 3, 0)])
    assert removed == ()
    with pikepdf.open(path) as out:
        assert_only_explicit(out)
        action = out.pages[0].obj.Annots[0].A
        assert action.S == Name.URI
        assert action.Next.S == Name.GoTo
        dest = action.Next.D
        assert dest[0].objgen == out.pages[2].obj.objgen
        assert [dest[i] for i in range(1, len(dest))] == [Name.XYZ, 10, 20, 0]
        links, _, dead_pages = page_details(out)
    assert links == (((3,),), (), ())
    assert dead_pages == ()


def test_indirect_name_in_named_link_destination_is_rebuilt_by_value(tmp_path):
    """An indirect tail element must not be copied; saving must not raise.

    Copying the dereferenced source objects (as the old rewrite did) makes pikepdf
    raise ForeignObjectError at save time when a tail element is indirect.
    """
    with pikepdf.Pdf.new() as pdf:
        for _ in range(2):
            pdf.add_blank_page()
        mode = pdf.make_indirect(Name("/XYZ"))
        top = pdf.make_indirect(Decimal("10.5"))
        add_legacy_dests(pdf, [("target", 2, (mode, top, 20, 0))])
        pdf.pages[0].obj.Annots = Array([link(dest=Name("/target"))])
        path, removed = compose(tmp_path, [pdf], [(0, 1, 0), (0, 2, 0)])
    assert removed == ()
    with pikepdf.open(path) as out:
        assert_only_explicit(out)
        dest = out.pages[0].obj.Annots[0].Dest
        assert dest[0].objgen == out.pages[1].obj.objgen
        assert [dest[i] for i in range(1, len(dest))] == [Name.XYZ, Decimal("10.5"), 20, 0]
        links, _, dead_pages = page_details(out)
    assert links == (((2,),), ())
    assert dead_pages == ()


def test_named_link_tail_is_rewritten_by_value_with_rounded_numbers(tmp_path):
    with pikepdf.Pdf.new() as pdf:
        for _ in range(2):
            pdf.add_blank_page()
        add_legacy_dests(pdf, [("precise", 2, (Name.XYZ, 10.5, 0.12345, None))])
        pdf.pages[0].obj.Annots = Array([link(dest=Name("/precise"))])
        path, removed = compose(tmp_path, [pdf], [(0, 1, 0), (0, 2, 0)])
    assert removed == ()
    with pikepdf.open(path) as out:
        dest = out.pages[0].obj.Annots[0].Dest
        tail = [dest[i] for i in range(1, len(dest))]
        assert tail == [Name.XYZ, Decimal("10.5"), Decimal("0.1234"), None]
        links, _, dead_pages = page_details(out)
    assert links == (((2,),), ())
    assert dead_pages == ()


def test_malformed_tail_falls_back_to_fit(tmp_path):
    with pikepdf.Pdf.new() as pdf:
        for _ in range(2):
            pdf.add_blank_page()
        add_legacy_dests(pdf, [("odd", 2, (String("not-a-fit"),))])
        pdf.pages[0].obj.Annots = Array([link(dest=Name("/odd"))])
        path, removed = compose(tmp_path, [pdf], [(0, 1, 0), (0, 2, 0)])
    assert removed == ()
    with pikepdf.open(path) as out:
        assert_only_explicit(out)
        dest = out.pages[0].obj.Annots[0].Dest
        assert dest[0].objgen == out.pages[1].obj.objgen
        assert [dest[i] for i in range(1, len(dest))] == [Name.Fit]
        links, _, dead_pages = page_details(out)
    assert links == (((2,),), ())
    assert dead_pages == ()
