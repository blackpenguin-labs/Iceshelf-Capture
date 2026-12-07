"""Synthetic outline PDF fixtures built with pikepdf at test time (#19b.1)."""

import pikepdf


def make_pdf(pages: int = 1) -> pikepdf.Pdf:
    pdf = pikepdf.new()
    for _ in range(pages):
        pdf.add_blank_page()
    return pdf


def add_item(pdf, title, dest=None, action=None, count=None):
    """One indirect outline item dictionary; /Parent, /First, /Next are wired later."""
    item = pikepdf.Dictionary(Title=pikepdf.String(title))
    if dest is not None:
        item["/Dest"] = dest
    if action is not None:
        item["/A"] = action
    if count is not None:
        item["/Count"] = count
    return pdf.make_indirect(item)


def wire_tree(tree, parent=None):
    """Wire one tree level of (item, children) pairs; returns the items of this level.

    Sets /Prev, /Next between siblings, /Parent on every item and /First, /Last on
    parents. Top-level items get no /Parent from here (the caller attaches the
    outline root instead).
    """
    made = [node for node, _ in tree]
    for left, right in zip(made, made[1:], strict=False):
        left["/Next"] = right
        right["/Prev"] = left
    if parent is not None and made:
        parent["/First"] = made[0]
        parent["/Last"] = made[-1]
        for item in made:
            item["/Parent"] = parent
    for item, children in tree:
        wire_tree(children, item)
    return made


def install_outline(pdf, tree, count=None):
    """Wire the tree and attach it to /Root /Outlines; returns the outline root."""
    top = wire_tree(tree)
    outlines = pdf.make_indirect(pikepdf.Dictionary(Type=pikepdf.Name("/Outlines")))
    for item in top:
        item["/Parent"] = outlines
    outlines["/First"] = top[0]
    outlines["/Last"] = top[-1]
    outlines["/Count"] = len(top) if count is None else count
    pdf.Root["/Outlines"] = outlines
    return outlines


def legacy_dests(pdf, **named):
    """The legacy /Dests dictionary with Name keys (PDF 1.1 destinations)."""
    dests = pikepdf.Dictionary()
    for name, dest in named.items():
        dests[pikepdf.Name("/" + name)] = dest
    pdf.Root["/Dests"] = dests


def name_tree_dests(pdf, **named):
    """The /Names /Dests name tree with String keys (PDF 1.2 destinations)."""
    pairs = []
    for name, dest in named.items():
        pairs.append(pikepdf.String(name))
        pairs.append(dest)
    pdf.Root["/Names"] = pikepdf.Dictionary(Dests=pikepdf.Dictionary(Names=pikepdf.Array(pairs)))


def shared_names_tree(pdf, kids, pairs):
    """A /Names /Dests tree whose kids all reference one shared indirect pairs array.

    An amplification shape: without deduplication, kids x pairs name pairs would be
    scanned. Every pair targets page 1 with a plain /Fit view; the keys are
    "dest0" .. "dest<pairs-1>".
    """
    entries = []
    for k in range(pairs):
        entries += [
            pikepdf.String(f"dest{k}"),
            pikepdf.Array([pdf.pages[0].obj, pikepdf.Name("/Fit")]),
        ]
    shared = pdf.make_indirect(pikepdf.Array(entries))
    leaves = [pikepdf.Dictionary(Names=shared) for _ in range(kids)]
    pdf.Root["/Names"] = pikepdf.Dictionary(Dests=pikepdf.Dictionary(Kids=pikepdf.Array(leaves)))


def flat_chain(pdf, count, title="item"):
    """A flat /Next chain of count items; returns the first item."""
    items = [add_item(pdf, f"{title} {k}") for k in range(count)]
    for left, right in zip(items, items[1:], strict=False):
        left["/Next"] = right
    return items[0]


def nested_chain(pdf, depth, title="level"):
    """A single /First chain of depth levels (items at depth 0..depth-1); first item."""
    items = [add_item(pdf, f"{title} {d}") for d in range(depth)]
    for parent, child in zip(items, items[1:], strict=False):
        parent["/First"] = child
    return items[0]
