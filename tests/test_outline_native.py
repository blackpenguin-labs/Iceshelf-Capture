"""Native outline extraction and writing on synthetic pikepdf fixtures (#19b)."""

import pikepdf
import pytest

from iceshelf_capture.models_outline import (
    MAX_OUTLINE_DEPTH,
    MAX_OUTLINE_ENTRIES,
    MAX_TITLE_CHARS,
    OutlineEntry,
    outline_digest,
)
from iceshelf_capture.native_feature_cleanup import compose_pages
from iceshelf_capture.native_features import MAX_GRAPH_DEPTH, MAX_GRAPH_NODES
from iceshelf_capture.native_ops import inventory
from iceshelf_capture.native_outline import (
    _TraversalLimit,
    destination_resolver,
    outline_entries,
    outline_items,
)
from iceshelf_capture.native_outline_write import write_outline
from tests.outline_native_helpers import (
    add_item,
    flat_chain,
    install_outline,
    legacy_dests,
    make_pdf,
    name_tree_dests,
    nested_chain,
    shared_names_tree,
)

E = OutlineEntry
FIT = ("/Fit",)
XYZ = ("/XYZ", "10.5", "0.1234", None)


def rich_outline_pdf():
    """A 5-page PDF whose outline covers every destination kind and shape."""
    pdf = make_pdf(5)
    explicit = pikepdf.Array([pdf.pages[1].obj, pikepdf.Name("/XYZ"), None, 700, None])
    legacy = pikepdf.Array([pdf.pages[2].obj, pikepdf.Name("/FitH"), 680])
    named = pikepdf.Array([pdf.pages[3].obj, pikepdf.Name("/FitV"), 100])
    legacy_dests(pdf, chapter=legacy)
    name_tree_dests(pdf, section=named)
    goto = pikepdf.Dictionary(S=pikepdf.Name("/GoTo"), D=pikepdf.String("section"))
    uri = pikepdf.Dictionary(S=pikepdf.Name("/URI"), URI=pikepdf.String("https://example.org/"))
    js = pikepdf.Dictionary(S=pikepdf.Name("/JavaScript"), JS=pikepdf.String("app.alert(1)"))
    a = add_item(pdf, "Kapitel Ä – 第一", dest=pikepdf.Name("/chapter"), count=2)
    a1 = add_item(pdf, "A.1", dest=explicit)
    a2 = add_item(pdf, "A.2", action=goto)
    b = add_item(pdf, "B", dest=pikepdf.Array([pdf.pages[4].obj, pikepdf.Name("/Fit")]), count=-1)
    b1 = add_item(pdf, "B.1", action=uri)
    c = add_item(pdf, "C", action=js)
    d = add_item(pdf, "D")
    d["/Title"] = 42  # a non-string title reads back as ""
    f = add_item(pdf, "F")
    del f["/Title"]  # a missing title reads back as ""
    e = add_item(pdf, "E")
    install_outline(
        pdf,
        [(a, [(a1, []), (a2, [])]), (b, [(b1, [])]), (c, []), (d, []), (f, []), (e, [])],
        count=8,
    )
    expected = (
        E(depth=0, title="Kapitel Ä – 第一", target=3, view=("/FitH", "680"), open=True),
        E(depth=1, title="A.1", target=2, view=("/XYZ", None, "700", None)),
        E(depth=1, title="A.2", target=4, view=("/FitV", "100")),
        E(depth=0, title="B", target=5, view=FIT),
        E(depth=1, title="B.1", action=True),
        E(depth=0, title="C", action=True),
        E(depth=0, title=""),
        E(depth=0, title=""),
        E(depth=0, title="E"),
    )
    return pdf, expected


def one_entry_pdf(title, dest=None, action=None):
    pdf = make_pdf(1)
    item = add_item(pdf, title, dest=dest, action=action)
    install_outline(pdf, [(item, [])])
    return pdf


def compose(tmp_path, source, mappings, name="result.pdf"):
    """Compose in memory, save the derivative, and return the reopened output."""
    derivative = pikepdf.new()
    try:
        removed = compose_pages(derivative, [source], mappings, name)
        path = tmp_path / name
        derivative.save(path)
    finally:
        derivative.close()
    return path, removed


def test_nested_outline_covers_all_destination_kinds():
    pdf, expected = rich_outline_pdf()
    assert outline_entries(pdf) == expected
    assert outline_items(pdf, destination_resolver(pdf)) == expected


def test_missing_outlines_or_first_is_empty():
    assert outline_entries(make_pdf(1)) == ()
    pdf = make_pdf(1)
    pdf.Root["/Outlines"] = pdf.make_indirect(pikepdf.Dictionary())
    assert outline_entries(pdf) == ()


def test_cycle_fails_closed():
    pdf = make_pdf(1)
    a, b = add_item(pdf, "a"), add_item(pdf, "b")
    a["/Next"] = b
    b["/Next"] = a
    install_outline(pdf, [(a, [])])
    assert outline_entries(pdf) is None
    pdf = make_pdf(1)
    a, b = add_item(pdf, "a"), add_item(pdf, "b")
    a["/First"] = b
    b["/First"] = a
    install_outline(pdf, [(a, [])])
    assert outline_entries(pdf) is None


def test_entry_count_bound_fails_closed():
    pdf = make_pdf(1)
    install_outline(pdf, [(flat_chain(pdf, MAX_OUTLINE_ENTRIES), [])])
    entries = outline_entries(pdf)
    assert entries is not None and len(entries) == MAX_OUTLINE_ENTRIES
    pdf = make_pdf(1)
    install_outline(pdf, [(flat_chain(pdf, MAX_OUTLINE_ENTRIES + 1), [])])
    assert outline_entries(pdf) is None


def test_depth_bound_fails_closed():
    pdf = make_pdf(1)
    install_outline(pdf, [(nested_chain(pdf, MAX_OUTLINE_DEPTH), [])])
    entries = outline_entries(pdf)
    assert entries is not None and len(entries) == MAX_OUTLINE_DEPTH
    pdf = make_pdf(1)
    install_outline(pdf, [(nested_chain(pdf, MAX_OUTLINE_DEPTH + 1), [])])
    assert outline_entries(pdf) is None


def test_title_length_bound_fails_closed():
    pdf = make_pdf(1)
    install_outline(pdf, [(add_item(pdf, "x" * MAX_TITLE_CHARS), [])])
    assert outline_entries(pdf) == (E(depth=0, title="x" * MAX_TITLE_CHARS),)
    pdf = make_pdf(1)
    install_outline(pdf, [(add_item(pdf, "x" * (MAX_TITLE_CHARS + 1)), [])])
    assert outline_entries(pdf) is None


def test_non_dictionary_next_or_first_fails_closed():
    pdf = make_pdf(1)
    a = add_item(pdf, "a")
    a["/Next"] = 42
    install_outline(pdf, [(a, [])])
    assert outline_entries(pdf) is None
    pdf = make_pdf(1)
    a = add_item(pdf, "a")
    a["/First"] = pikepdf.String("child")
    install_outline(pdf, [(a, [])])
    assert outline_entries(pdf) is None
    pdf = make_pdf(1)
    pdf.Root["/Outlines"] = pdf.make_indirect(pikepdf.Dictionary(First=42))
    assert outline_entries(pdf) is None


def test_unresolvable_and_foreign_targets_stay_title_only():
    pdf = make_pdf(2)
    non_page = pdf.make_indirect(pikepdf.Dictionary(X=1))
    n = add_item(pdf, "n", dest=pikepdf.Name("/missing"))
    f = add_item(pdf, "f", dest=pikepdf.Array([non_page, pikepdf.Name("/Fit")]))
    install_outline(pdf, [(n, []), (f, [])])
    expected = (E(depth=0, title="n"), E(depth=0, title="f"))
    assert outline_entries(pdf) == expected
    assert outline_items(pdf, destination_resolver(pdf)) == expected


def test_limited_name_tree_makes_named_items_title_only():
    pdf = make_pdf(2)
    leaf = pikepdf.Dictionary(
        Names=pikepdf.Array(
            [pikepdf.String("d"), pikepdf.Array([pdf.pages[0].obj, pikepdf.Name("/Fit")])]
        )
    )
    for _ in range(MAX_GRAPH_DEPTH + 2):
        leaf = pikepdf.Dictionary(Kids=pikepdf.Array([leaf]))
    pdf.Root["/Names"] = pikepdf.Dictionary(Dests=leaf)
    named = add_item(pdf, "n", dest=pikepdf.String("d"))
    direct = add_item(pdf, "d", dest=pikepdf.Array([pdf.pages[1].obj, pikepdf.Name("/Fit")]))
    install_outline(pdf, [(named, []), (direct, [])])
    assert outline_entries(pdf) == (
        E(depth=0, title="n", unresolved=True),
        E(depth=0, title="d", target=2, view=FIT),
    )


def test_action_flag_distinguishes_plain_goto_from_other_actions():
    pdf = make_pdf(2)
    uri = add_item(
        pdf, "uri", action=pikepdf.Dictionary(S=pikepdf.Name("/URI"), URI=pikepdf.String("u:1"))
    )
    js = add_item(
        pdf,
        "js",
        action=pikepdf.Dictionary(S=pikepdf.Name("/JavaScript"), JS=pikepdf.String("app.alert(1)")),
    )
    chained = add_item(
        pdf,
        "chained",
        action=pikepdf.Dictionary(
            S=pikepdf.Name("/GoTo"),
            D=pikepdf.Array([pdf.pages[0].obj, pikepdf.Name("/Fit")]),
            Next=pikepdf.Dictionary(S=pikepdf.Name("/GoTo"), D=pikepdf.String("later")),
        ),
    )
    goto = add_item(
        pdf,
        "goto",
        action=pikepdf.Dictionary(
            S=pikepdf.Name("/GoTo"), D=pikepdf.Array([pdf.pages[0].obj, pikepdf.Name("/Fit")])
        ),
    )
    dest = add_item(pdf, "dest", dest=pikepdf.Array([pdf.pages[1].obj, pikepdf.Name("/Fit")]))
    install_outline(pdf, [(uri, []), (js, []), (chained, []), (goto, []), (dest, [])])
    assert [(e.title, e.target, e.view, e.action) for e in outline_entries(pdf)] == [
        ("uri", None, (), True),
        ("js", None, (), True),
        ("chained", 1, FIT, True),
        ("goto", 1, FIT, False),
        ("dest", 2, FIT, False),
    ]


def test_views_round_to_four_decimals_and_non_plain_tails_read_as_fit():
    pdf = make_pdf(2)
    precise = add_item(
        pdf,
        "precise",
        dest=pikepdf.Array([pdf.pages[0].obj, pikepdf.Name("/XYZ"), 10.5, 0.12345, None]),
    )
    integer = add_item(
        pdf, "integer", dest=pikepdf.Array([pdf.pages[1].obj, pikepdf.Name("/FitH"), 750])
    )
    string_tail = add_item(
        pdf, "string", dest=pikepdf.Array([pdf.pages[0].obj, pikepdf.String("nope")])
    )
    numeric_mode = add_item(pdf, "numeric", dest=pikepdf.Array([pdf.pages[0].obj, 42, 1]))
    no_tail = add_item(pdf, "bare", dest=pikepdf.Array([pdf.pages[1].obj]))
    install_outline(
        pdf,
        [(precise, []), (integer, []), (string_tail, []), (numeric_mode, []), (no_tail, [])],
    )
    assert [(e.title, e.view) for e in outline_entries(pdf)] == [
        ("precise", XYZ),
        ("integer", ("/FitH", "750")),
        ("string", FIT),
        ("numeric", FIT),
        ("bare", FIT),
    ]


def test_write_outline_round_trips_views_exactly(tmp_path):
    entries = (
        E(depth=0, title="Kapitel Ä – 第一", target=1, view=("/XYZ", None, "842", None), open=True),
        E(depth=1, title="A.1", target=2, view=("/FitH", "700")),
        E(depth=0, title="B", target=3, view=FIT),
        E(depth=1, title="B.1", target=4, view=("/XYZ", "10", "20", "3.5")),
        E(depth=0, title="C"),
    )
    derivative = make_pdf(4)
    write_outline(derivative, entries)
    outlines = derivative.Root["/Outlines"]
    assert outlines["/Type"] == pikepdf.Name("/Outlines")
    assert outlines["/Count"] == 4
    assert outlines["/First"]["/Count"] == 1  # A is open with one visible child.
    assert outlines["/First"]["/Next"]["/Count"] == -1  # B is closed with one child.
    by_title = {
        "Kapitel Ä – 第一": outlines["/First"],
        "A.1": outlines["/First"]["/First"],
        "B": outlines["/First"]["/Next"],
        "B.1": outlines["/First"]["/Next"]["/First"],
    }
    for title, (target, view) in {
        "Kapitel Ä – 第一": (1, ("/XYZ", None, "842", None)),
        "A.1": (2, ("/FitH", "700")),
        "B": (3, FIT),
        "B.1": (4, ("/XYZ", "10", "20", "3.5")),
    }.items():
        dest = by_title[title]["/Dest"]
        assert dest[0].objgen == derivative.pages[target - 1].obj.objgen
        assert [str(v) if v is not None else None for v in dest[1:]] == list(view)
        assert "/A" not in by_title[title]
    path = tmp_path / "outlined.pdf"
    derivative.save(str(path))
    with pikepdf.open(str(path)) as reopened:
        # Views read back exactly: normalize/write/read is a fixed point.
        assert outline_entries(reopened) == entries


def test_written_items_never_carry_actions():
    derivative = make_pdf(1)
    entries = (
        E(depth=0, title="kept", target=1, view=("/FitV", "100"), action=True),
        E(depth=0, title="stripped", action=True),
    )
    write_outline(derivative, entries)
    outlines = derivative.Root["/Outlines"]
    first, second = outlines["/First"], outlines["/First"]["/Next"]
    assert "/A" not in first and "/A" not in second
    assert first["/Dest"][0].objgen == derivative.pages[0].obj.objgen
    assert tuple(first["/Dest"][1:]) == (pikepdf.Name("/FitV"), 100)
    assert "/Dest" not in second


def test_non_plain_source_tail_writes_a_plain_fit_destination(tmp_path):
    source = make_pdf(1)
    exotic = add_item(
        source, "exotic", dest=pikepdf.Array([source.pages[0].obj, pikepdf.String("x")])
    )
    install_outline(source, [(exotic, [])])
    entries = outline_entries(source)
    assert entries[0].view == FIT
    derivative = make_pdf(1)
    write_outline(derivative, entries)
    dest = derivative.Root["/Outlines"]["/First"]["/Dest"]
    assert dest[0].objgen == derivative.pages[0].obj.objgen
    assert tuple(dest[1:]) == (pikepdf.Name("/Fit"),)


def test_write_outline_empty_entries_leave_no_outlines():
    derivative = make_pdf(1)
    write_outline(derivative, ())
    assert "/Outlines" not in derivative.Root
    stale = derivative.make_indirect(pikepdf.Dictionary(First=add_item(derivative, "x")))
    derivative.Root["/Outlines"] = stale
    write_outline(derivative, ())
    assert "/Outlines" not in derivative.Root


def test_indirect_name_in_outline_destination_survives_compose_and_save(tmp_path):
    source = make_pdf(2)
    mode = source.make_indirect(pikepdf.Name("/XYZ"))
    top = source.make_indirect(10.5)
    item = add_item(source, "v", dest=pikepdf.Array([source.pages[0].obj, mode, top, 20, None]))
    install_outline(source, [(item, [])])
    expected = (E(depth=0, title="v", target=1, view=("/XYZ", "10.5", "20", None)),)
    assert outline_entries(source) == expected
    path, removed = compose(tmp_path, source, [(0, 1, 0), (0, 2, 0)])
    assert removed == ()
    with pikepdf.open(path) as reopened:  # no ForeignObjectError at save
        assert outline_entries(reopened) == expected


def test_shared_names_array_amplification_stays_bounded_and_fast(monkeypatch):
    pdf = make_pdf(1)
    shared_names_tree(pdf, kids=4000, pairs=4000)
    shared = pdf.Root.Names.Dests.Kids[0].Names.objgen
    getitem = pikepdf.Object.__getitem__
    accesses = 0

    def counted_getitem(obj, key):
        nonlocal accesses
        if obj.objgen == shared:
            accesses += 1
        return getitem(obj, key)

    monkeypatch.setattr(pikepdf.Object, "__getitem__", counted_getitem)
    resolve = destination_resolver(pdf)
    # One key and one value read per pair, independent of the number of kids.
    assert accesses == 2 * 4000
    found = resolve(pikepdf.String("dest3999"))
    assert isinstance(found, pikepdf.Array)
    assert found[0].objgen == pdf.pages[0].obj.objgen
    assert resolve(pikepdf.String("missing")) is None


def test_name_pair_budget_across_distinct_arrays_limits_the_tree():
    pdf = make_pdf(1)
    # Five distinct indirect arrays of 4000 pairs each: 20000 > MAX_NAME_PAIRS.
    leaves = []
    for k in range(5):
        entries = []
        for j in range(4000):
            entries += [
                pikepdf.String(f"d{k}-{j}"),
                pikepdf.Array([pdf.pages[0].obj, pikepdf.Name("/Fit")]),
            ]
        leaves.append(pdf.make_indirect(pikepdf.Dictionary(Names=pikepdf.Array(entries))))
    pdf.Root["/Names"] = pikepdf.Dictionary(Dests=pikepdf.Dictionary(Kids=pikepdf.Array(leaves)))
    resolve = destination_resolver(pdf)
    with pytest.raises(_TraversalLimit):
        resolve(pikepdf.String("d4-3999"))


def test_name_pair_budget_counts_legacy_entries():
    pdf = make_pdf(1)
    pairs = []
    for k in range(4000):
        pairs += [
            pikepdf.String(f"t{k}"),
            pikepdf.Array([pdf.pages[0].obj, pikepdf.Name("/Fit")]),
        ]
    arrays = [pdf.make_indirect(pikepdf.Array(pairs)) for _ in range(4)]
    leaves = [pikepdf.Dictionary(Names=array) for array in arrays]
    tree = pikepdf.Dictionary(Dests=pikepdf.Dictionary(Kids=pikepdf.Array(leaves)))
    # The tree alone (16000 pairs) stays within the budget and resolves.
    pdf.Root["/Names"] = tree
    assert destination_resolver(pdf)(pikepdf.String("t3999")) is not None
    # Legacy /Dests entries count towards the same budget and tip it over.
    legacy = pikepdf.Dictionary()
    for k in range(4000):
        legacy[pikepdf.Name(f"/n{k}")] = pikepdf.Array([pdf.pages[0].obj, pikepdf.Name("/Fit")])
    pdf.Root["/Dests"] = legacy
    with pytest.raises(_TraversalLimit):
        destination_resolver(pdf)(pikepdf.String("t3999"))


def test_inventory_reports_outline_digest_in_both_modes(tmp_path):
    pdf, expected = rich_outline_pdf()
    path = tmp_path / "rich.pdf"
    pdf.save(str(path))
    result = inventory(str(path))
    assert result.outline == expected
    assert result.outline_digest == outline_digest(expected)
    checked = inventory(str(path), verify_limit=1024 * 1024)
    assert checked.outline == ()  # verification responses carry no titles
    assert checked.outline_digest == outline_digest(expected)
    empty = tmp_path / "empty.pdf"
    make_pdf(1).save(str(empty))
    assert inventory(str(empty)).outline_digest == outline_digest(())


def test_resolver_counts_a_shared_array_once_but_limits_oversized_trees():
    pdf = make_pdf(1)
    shared_names_tree(pdf, kids=3, pairs=100)
    resolve = destination_resolver(pdf)
    assert resolve(pikepdf.String("dest99")) is not None
    pdf.Root["/Names"] = pikepdf.Dictionary(
        Dests=pikepdf.Dictionary(
            Kids=pikepdf.Array([pikepdf.Dictionary() for _ in range(MAX_GRAPH_NODES + 1)])
        )
    )
    with pytest.raises(_TraversalLimit):
        destination_resolver(pdf)(pikepdf.String("x"))
