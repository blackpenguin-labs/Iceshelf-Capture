"""Synthetic outline and named-destination PDF fixtures built with pikepdf (#19b.1)."""

import json
from pathlib import Path

import pikepdf
from pikepdf import Array, Dictionary, Name, String

from iceshelf_capture.native_outline import destination_resolver
from iceshelf_capture.publication import canonical_json


def make_blank_pdf(pages: int = 5) -> pikepdf.Pdf:
    """Create a new blank PDF with the requested page count."""
    pdf = pikepdf.new()
    for _ in range(pages):
        pdf.add_blank_page()
    return pdf


def add_outline_item(
    pdf: pikepdf.Pdf,
    title: str,
    *,
    dest: Array | Name | String | None = None,
    action: Dictionary | None = None,
    count: int | None = None,
) -> pikepdf.Object:
    """Create one indirect outline item dictionary."""
    item = Dictionary(Title=String(title))
    if dest is not None:
        item["/Dest"] = dest
    if action is not None:
        item["/A"] = action
    if count is not None:
        item["/Count"] = count
    return pdf.make_indirect(item)


def wire_outline_level(items: list[pikepdf.Object], parent: pikepdf.Object | None = None) -> None:
    """Wire siblings with /Prev and /Next, and attach to parent if given."""
    for left, right in zip(items, items[1:], strict=False):
        left["/Next"] = right
        right["/Prev"] = left
    if parent is not None and items:
        parent["/First"] = items[0]
        parent["/Last"] = items[-1]
        for item in items:
            item["/Parent"] = parent


def walk_outline(pdf: pikepdf.Pdf) -> list[tuple[int, str, int | None, bool]]:
    """Walk /Root /Outlines in document order (pre-order depth-first).

    Returns a list of (depth, title, output_page_index_or_none, is_open) tuples.
    depth: 0-based outline depth (0 for top-level).
    title: text title of the outline entry.
    output_page_index_or_none: 0-based page index in pdf.pages if targeted, else None.
    is_open: True if the entry has positive /Count, False otherwise.
    """
    root = pdf.Root.get("/Outlines")
    if not root or "/First" not in root:
        return []

    page_indices = {page.obj.objgen: idx for idx, page in enumerate(pdf.pages)}
    resolve = destination_resolver(pdf)
    result: list[tuple[int, str, int | None, bool]] = []
    visited: set[tuple[int, int]] = set()

    def walk(node: pikepdf.Object, depth: int) -> None:
        curr: pikepdf.Object | None = node
        while curr is not None:
            objgen = curr.objgen
            if objgen != (0, 0):
                if objgen in visited:
                    break
                visited.add(objgen)

            title = str(curr.get("/Title", ""))
            count = curr.get("/Count")
            is_open = isinstance(count, int) and not isinstance(count, bool) and count > 0

            dest = curr.get("/Dest")
            if dest is None and "/A" in curr and curr.A.get("/S") == "/GoTo":
                dest = curr.A.get("/D")

            target_idx: int | None = None
            resolved = resolve(dest) if dest is not None else None
            if (
                isinstance(resolved, pikepdf.Array)
                and len(resolved) > 0
                and isinstance(resolved[0], pikepdf.Dictionary)
            ):
                target_idx = page_indices.get(resolved[0].objgen)

            result.append((depth, title, target_idx, is_open))

            if "/First" in curr:
                walk(curr["/First"], depth + 1)
            curr = curr.get("/Next")

    walk(root["/First"], 0)
    return result


def page_link_destinations(page: pikepdf.Page) -> list[pikepdf.Array]:
    """Extract explicit destination arrays from Link annotations on the page."""
    annots = page.obj.get("/Annots", ())
    destinations: list[pikepdf.Array] = []
    for annot in annots:
        if annot.get("/Subtype") == pikepdf.Name.Link:
            if "/Dest" in annot and isinstance(annot["/Dest"], pikepdf.Array):
                destinations.append(annot["/Dest"])
            elif "/A" in annot and annot.A.get("/S") == pikepdf.Name.GoTo:
                d = annot.A.get("/D")
                if isinstance(d, pikepdf.Array):
                    destinations.append(d)
    return destinations


def read_feature_report(output_dir: Path) -> dict:
    """Read features.json, assert canonical formatting, and return the report dict."""
    path = output_dir / "features.json"
    data = path.read_bytes()
    report = json.loads(data.decode("utf-8"))
    assert data == canonical_json(report) + b"\n"
    return report


def make_rich_outline_pdf(path: Path, *, include_links: bool = True) -> Path:
    """A 5-page PDF exercising outline structures and named destinations."""
    with make_blank_pdf(5) as pdf:
        p1, p2, p3, p4, p5 = [p.obj for p in pdf.pages]

        # Legacy /Dests with Name keys
        dests = Dictionary()
        dests["/chap1"] = Array([p1, Name("/XYZ"), 10, 20, 0])
        dests["/sec2.1"] = Array([p5, Name("/FitV"), 100])
        pdf.Root["/Dests"] = dests

        # /Names /Dests name tree with String keys
        leaf = pdf.make_indirect(
            Dictionary(
                Names=Array(
                    [
                        String("sec1.1"),
                        Array([p2, Name("/FitH"), 750]),
                        String("sec1.2"),
                        Array([p3, Name("/Fit")]),
                    ]
                )
            )
        )
        pdf.Root["/Names"] = Dictionary(Dests=Dictionary(Kids=Array([leaf])))

        if include_links:
            links = [
                Dictionary(
                    Subtype=Name.Link,
                    Rect=Array([0, 0, 10, 10]),
                    Dest=Name("/chap1"),
                ),
                Dictionary(
                    Subtype=Name.Link,
                    Rect=Array([10, 10, 20, 20]),
                    Dest=String("sec1.1"),
                ),
                Dictionary(
                    Subtype=Name.Link,
                    Rect=Array([20, 20, 30, 30]),
                    A=Dictionary(S=Name.GoTo, D=String("sec1.2")),
                ),
                Dictionary(
                    Subtype=Name.Link,
                    Rect=Array([30, 30, 40, 40]),
                    A=Dictionary(S=Name.GoTo, D=Name("/sec2.1")),
                ),
                Dictionary(
                    Subtype=Name.Link,
                    Rect=Array([40, 40, 50, 50]),
                    Dest=Name("/unresolvable_legacy"),
                ),
                Dictionary(
                    Subtype=Name.Link,
                    Rect=Array([50, 50, 60, 60]),
                    Dest=String("missing_tree_dest"),
                ),
            ]
            pdf.pages[0].obj["/Annots"] = Array(links)

        # Build outline:
        # 1. "Kapitel Ä – 第一" (open, count=2, dest=/chap1)
        #    1.1. "Abschnitt 1.1" (dest="sec1.1")
        #    1.2. "Abschnitt 1.2" (action=GoTo "sec1.2")
        # 2. "Kapitel 2" (closed, count=-2, dest=[p4, /Fit])
        #    2.1. "Abschnitt 2.1" (dest=/sec2.1)
        #    2.2. "External Doc" (action=URI)
        # 3. "Script Entry" (action=JavaScript)
        # 4. "Anhang" (title-only)
        c1 = add_outline_item(pdf, "Kapitel Ä – 第一", dest=Name("/chap1"), count=2)
        c1_1 = add_outline_item(pdf, "Abschnitt 1.1", dest=String("sec1.1"))
        c1_2 = add_outline_item(
            pdf,
            "Abschnitt 1.2",
            action=Dictionary(S=Name.GoTo, D=String("sec1.2")),
        )
        wire_outline_level([c1_1, c1_2], c1)

        c2 = add_outline_item(pdf, "Kapitel 2", dest=Array([p4, Name.Fit]), count=-2)
        c2_1 = add_outline_item(pdf, "Abschnitt 2.1", dest=Name("/sec2.1"))
        c2_2 = add_outline_item(
            pdf,
            "External Doc",
            action=Dictionary(S=Name.URI, URI=String("https://example.org")),
        )
        wire_outline_level([c2_1, c2_2], c2)

        c3 = add_outline_item(
            pdf,
            "Script Entry",
            action=Dictionary(S=Name.JavaScript, JS=String("app.alert(1)")),
        )
        c4 = add_outline_item(pdf, "Anhang")

        top = [c1, c2, c3, c4]
        outlines = pdf.make_indirect(
            Dictionary(
                Type=Name.Outlines,
                First=top[0],
                Last=top[-1],
                Count=len(top) + 2,
            )
        )
        wire_outline_level(top, outlines)
        pdf.Root["/Outlines"] = outlines

        pdf.save(path, fix_metadata_version=False)
    return path


def make_clean_outline_pdf(path: Path) -> Path:
    """A 4-page PDF with a clean outline where every entry has an explicit destination."""
    with make_blank_pdf(4) as pdf:
        p1, p2, p3, p4 = [p.obj for p in pdf.pages]

        c1 = add_outline_item(pdf, "Kapitel 1", dest=Array([p1, Name.Fit]), count=1)
        c1_1 = add_outline_item(pdf, "Abschnitt 1.1", dest=Array([p2, Name.Fit]))
        wire_outline_level([c1_1], c1)

        c2 = add_outline_item(pdf, "Kapitel 2", dest=Array([p3, Name.Fit]), count=-1)
        c2_1 = add_outline_item(pdf, "Abschnitt 2.1", dest=Array([p4, Name.Fit]))
        wire_outline_level([c2_1], c2)

        top = [c1, c2]
        outlines = pdf.make_indirect(
            Dictionary(
                Type=Name.Outlines,
                First=top[0],
                Last=top[-1],
                Count=3,
            )
        )
        wire_outline_level(top, outlines)
        pdf.Root["/Outlines"] = outlines

        pdf.save(path, fix_metadata_version=False)
    return path


def make_second_input_pdf(path: Path) -> Path:
    """A 4-page PDF reusing the destination names /chap1 and sec1.1 for different pages."""
    with make_blank_pdf(4) as pdf:
        p1, p2, p3, p4 = [p.obj for p in pdf.pages]

        dests = Dictionary()
        dests["/chap1"] = Array([p4, Name.Fit])
        dests["/sec2.1"] = Array([p2, Name("/FitH"), 400])
        pdf.Root["/Dests"] = dests

        leaf = pdf.make_indirect(
            Dictionary(Names=Array([String("sec1.1"), Array([p3, Name("/FitV"), 200])]))
        )
        pdf.Root["/Names"] = Dictionary(Dests=Dictionary(Kids=Array([leaf])))

        links = [
            Dictionary(
                Subtype=Name.Link,
                Rect=Array([0, 0, 15, 15]),
                Dest=Name("/chap1"),
            ),
            Dictionary(
                Subtype=Name.Link,
                Rect=Array([15, 15, 30, 30]),
                Dest=String("sec1.1"),
            ),
        ]
        pdf.pages[0].obj["/Annots"] = Array(links)

        c1 = add_outline_item(pdf, "Zweites Dokument", dest=Array([p1, Name.Fit]), count=1)
        c1_1 = add_outline_item(pdf, "Zweig B", dest=Name("/chap1"))
        wire_outline_level([c1_1], c1)

        top = [c1]
        outlines = pdf.make_indirect(
            Dictionary(
                Type=Name.Outlines,
                First=top[0],
                Last=top[-1],
                Count=2,
            )
        )
        wire_outline_level(top, outlines)
        pdf.Root["/Outlines"] = outlines

        pdf.save(path, fix_metadata_version=False)
    return path


def make_cyclic_outline_pdf(path: Path) -> Path:
    """A PDF with a cycle in its outline (/Next cycle)."""
    with make_blank_pdf(1) as pdf:
        a = add_outline_item(pdf, "item a")
        b = add_outline_item(pdf, "item b")
        a["/Next"] = b
        b["/Next"] = a
        outlines = pdf.make_indirect(Dictionary(Type=Name.Outlines, First=a, Last=b, Count=2))
        a["/Parent"] = outlines
        b["/Parent"] = outlines
        pdf.Root["/Outlines"] = outlines
        pdf.save(path, fix_metadata_version=False)
    return path


def make_oversized_outline_pdf(path: Path, count: int = 1100) -> Path:
    """A PDF with 1100 outline items (> MAX_OUTLINE_ENTRIES = 1024)."""
    with make_blank_pdf(1) as pdf:
        items = [pdf.make_indirect(Dictionary(Title=String(f"item {k}"))) for k in range(count)]
        for left, right in zip(items, items[1:], strict=False):
            left["/Next"] = right
            right["/Prev"] = left
        outlines = pdf.make_indirect(
            Dictionary(Type=Name.Outlines, First=items[0], Last=items[-1], Count=count)
        )
        for item in items:
            item["/Parent"] = outlines
        pdf.Root["/Outlines"] = outlines
        pdf.save(path, fix_metadata_version=False)
    return path


def make_many_targeted_outline_pdf(path: Path, count: int, *, title_length: int = 20) -> Path:
    """One page with a bounded flat outline, for merge and verification-size regressions."""
    with make_blank_pdf(1) as pdf:
        items = [
            add_outline_item(
                pdf,
                f"{k:04d}".ljust(title_length, "x"),
                dest=Array([pdf.pages[0].obj, Name.Fit]),
            )
            for k in range(count)
        ]
        root = pdf.make_indirect(Dictionary(Type=Name.Outlines, Count=count))
        wire_outline_level(items, root)
        pdf.Root.Outlines = root
        pdf.save(path, fix_metadata_version=False)
    return path


def make_deep_outline_pdf(path: Path, depth: int = 33) -> Path:
    """A PDF with 33 levels of nested outlines (>= MAX_OUTLINE_DEPTH = 32)."""
    with make_blank_pdf(1) as pdf:
        items = [pdf.make_indirect(Dictionary(Title=String(f"level {d}"))) for d in range(depth)]
        for parent, child in zip(items, items[1:], strict=False):
            parent["/First"] = child
            parent["/Last"] = child
            child["/Parent"] = parent
        outlines = pdf.make_indirect(
            Dictionary(Type=Name.Outlines, First=items[0], Last=items[0], Count=1)
        )
        items[0]["/Parent"] = outlines
        pdf.Root["/Outlines"] = outlines
        pdf.save(path, fix_metadata_version=False)
    return path


def make_long_title_outline_pdf(path: Path, length: int = 300) -> Path:
    """A PDF with an outline title of 300 characters (> MAX_TITLE_CHARS = 256)."""
    with make_blank_pdf(1) as pdf:
        item = add_outline_item(pdf, "X" * length)
        outlines = pdf.make_indirect(Dictionary(Type=Name.Outlines, First=item, Last=item, Count=1))
        item["/Parent"] = outlines
        pdf.Root["/Outlines"] = outlines
        pdf.save(path, fix_metadata_version=False)
    return path


def layout_bytes(outputs, excluded=()):
    """layout/1 JSON for the given output page lists and explicitly excluded pages."""
    return json.dumps(
        {
            "schema_version": "layout/1",
            "outputs": [{"pages": pages} for pages in outputs],
            "exclusions": [{"page": page, "reason": "not needed"} for page in excluded],
        }
    ).encode()
