"""Work bounds for destination tails and name-tree keys (#19b.1 review follow-up)."""

import pikepdf
import pytest
from pikepdf import Array, Dictionary, Name, String

from iceshelf_capture import native_outline
from iceshelf_capture.native_features import _TraversalLimit
from iceshelf_capture.native_outline import (
    MAX_KEY_BYTES,
    destination_resolver,
    outline_entries,
    pdf_view,
    view_of,
)


def _pdf(pages=1):
    pdf = pikepdf.new()
    for _ in range(pages):
        pdf.add_blank_page()
    return pdf


def test_oversized_tails_fall_back_without_being_walked(monkeypatch):
    pdf = _pdf()
    page = pdf.pages[0].obj
    assert pdf_view(Array([page, Name.XYZ, 1, 2, 3])) == ("/XYZ", 1, 2, 3)
    assert view_of(Array([page, Name.FitR, 1, 2, 3, 4])) == ("/FitR", "1", "2", "3", "4")
    huge = pdf.make_indirect(Array([page, Name.XYZ, *range(200_000)]))
    assert pdf_view(huge) is None and view_of(huge) == ("/Fit",)
    root = pdf.make_indirect(Dictionary(Type=Name.Outlines))
    items = [pdf.make_indirect(Dictionary(Title=String(str(k)), Dest=huge)) for k in range(1000)]
    for k, item in enumerate(items):
        item.Parent = root
        if k:
            item.Prev = items[k - 1]
            items[k - 1].Next = item
    root.First, root.Last, root.Count = items[0], items[-1], len(items)
    pdf.Root.Outlines = root
    getitem, iterate = pikepdf.Object.__getitem__, pikepdf.Object.__iter__
    accesses = 0

    def bounded_getitem(obj, key):
        nonlocal accesses
        if obj.objgen == huge.objgen:
            # Only the target page may be read, never a tail element or slice.
            assert key == 0
            accesses += 1
        return getitem(obj, key)

    def bounded_iter(obj):
        assert obj.objgen != huge.objgen, "Oversized destination was walked"
        return iterate(obj)

    monkeypatch.setattr(pikepdf.Object, "__getitem__", bounded_getitem)
    monkeypatch.setattr(pikepdf.Object, "__iter__", bounded_iter)
    entries = outline_entries(pdf)
    assert accesses == 2 * len(items)
    assert len(entries) == 1000 and {e.view for e in entries} == {("/Fit",)}


def test_an_item_with_an_undecidable_name_is_marked_unresolved():
    pdf = _pdf()
    item = pdf.make_indirect(
        Dictionary(Title=String("chapter"), Dest=String(b"k" * (MAX_KEY_BYTES + 1)))
    )
    pdf.Root.Outlines = Dictionary(First=item, Last=item, Count=1)
    (entry,) = outline_entries(pdf)
    assert entry.unresolved and entry.target is None
    item.Dest = String("unknown")
    (entry,) = outline_entries(pdf)
    assert not entry.unresolved and entry.target is None


def test_shared_long_keys_are_converted_once_and_never_resolve(monkeypatch):
    pdf = _pdf()
    page = pdf.pages[0].obj
    big = pdf.make_indirect(String(b"k" * (4 * 1024 * 1024)))
    pairs = []
    for _ in range(4000):
        pairs += [big, Array([page, Name.Fit])]
    pairs += [String("ok"), Array([page, Name.Fit])]
    pdf.Root.Names = Dictionary(Dests=Dictionary(Names=Array(pairs)))
    conversions = 0

    def counted_bytes(value):
        nonlocal conversions
        if value.objgen == big.objgen:
            conversions += 1
        return bytes(value)

    monkeypatch.setattr(native_outline, "bytes", counted_bytes, raising=False)
    resolve = destination_resolver(pdf)
    for _ in range(1000):
        with pytest.raises(_TraversalLimit):  # undecidable, not absent
            resolve(big)
    assert conversions == 1
    assert resolve(String("ok"))[0].objgen == page.objgen
    assert resolve(String(b"k" * MAX_KEY_BYTES)) is None
