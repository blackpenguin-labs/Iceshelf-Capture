"""Read annotation dependencies and bounded article-thread page membership."""

import pikepdf

from iceshelf_capture.models_annotation import AnnotationReference
from iceshelf_capture.native_form_strays import MAX_NODES, _Unknown


class InvalidArticle(_Unknown):
    """A malformed article thread, including a bead outside the page tree."""


def same(left, right):
    if not isinstance(left, pikepdf.Dictionary) or not isinstance(right, pikepdf.Dictionary):
        return False
    if left.objgen != (0, 0) or right.objgen != (0, 0):
        return left.objgen == right.objgen
    return left == right


def page_number(pages, target):
    return next((n for n, page in enumerate(pages, 1) if same(page.obj, target)), None)


def article_pages(page, pages):
    """All /P dependencies of threads starting at page /B; malformed means unknown."""
    beads = page.obj.get("/B", pikepdf.Array())
    if not isinstance(beads, pikepdf.Array):
        raise InvalidArticle
    required, visits = set(), 0
    for bead in beads:
        if not isinstance(bead, pikepdf.Dictionary):
            raise InvalidArticle
        # /T is required only on the first bead. Find it along /N when a
        # page's /B starts at a later bead of a well-formed circular thread.
        seed, searched = bead, set()
        while "/T" not in seed:
            visits += 1
            if visits >= MAX_NODES:
                raise _Unknown
            if seed.objgen == (0, 0) or seed.objgen in searched:
                raise InvalidArticle
            searched.add(seed.objgen)
            seed = seed.get("/N")
            if not isinstance(seed, pikepdf.Dictionary):
                raise InvalidArticle
        thread = seed.get("/T")
        if not isinstance(thread, pikepdf.Dictionary) or thread.objgen == (0, 0):
            raise InvalidArticle
        first = thread.get("/F")
        node, seen, includes, chain = first, set(), False, []
        while True:
            visits += 1
            if visits >= MAX_NODES:
                raise _Unknown
            if not isinstance(node, pikepdf.Dictionary):
                raise InvalidArticle
            # Beads and threads must be indirect, so cycles have stable identities.
            if node.objgen == (0, 0) or node.objgen in seen:
                raise InvalidArticle
            seen.add(node.objgen)
            if "/T" in node and not same(node["/T"], thread):
                raise InvalidArticle
            chain.append(node)
            includes |= same(node, bead)
            number = page_number(pages, node.get("/P"))
            if number is None:
                raise InvalidArticle
            required.add(number)
            node = node.get("/N")
            if same(node, first):
                break
        if not includes:
            raise InvalidArticle
        for index, node in enumerate(chain):
            if "/V" in node and not same(node["/V"], chain[index - 1]):
                raise InvalidArticle
    return tuple(sorted(required))


def annotation_references(pdf):
    pages = list(pdf.pages)
    placements, invalid = {}, set()
    visits = 0
    for number, page in enumerate(pages, 1):
        annots = page.obj.get("/Annots", pikepdf.Array())
        if not isinstance(annots, pikepdf.Array):
            invalid.add(number)
            continue
        for annot in annots:
            visits += 1
            if visits >= MAX_NODES:
                return tuple(
                    (AnnotationReference(kind="reply", pages=(), unsupported=True),) for _ in pages
                )
            if not isinstance(annot, pikepdf.Dictionary):
                invalid.add(number)
            elif annot.objgen != (0, 0):
                placements.setdefault(annot.objgen, set()).add(number)
    evidence = []
    for number, page in enumerate(pages, 1):
        refs = []
        if number in invalid:
            refs.append(AnnotationReference(kind="reply", pages=(), unsupported=True))
        else:
            for annot in page.obj.get("/Annots", ()):
                if not isinstance(annot, pikepdf.Dictionary):
                    continue
                edges = [("/IRT", "reply"), ("/Popup", "popup"), ("/P", "page reference")]
                if annot.get("/Subtype") == pikepdf.Name.Popup:
                    edges.append(("/Parent", "popup"))
                for key, kind in edges:
                    if key not in annot:
                        continue
                    target = annot[key]
                    if key == "/P" and same(target, page.obj):
                        continue
                    if key == "/P":
                        target_number = page_number(pages, target)
                        required = () if target_number is None else (target_number,)
                        unsupported = target_number is None
                    else:
                        required = ()
                        if isinstance(target, pikepdf.Dictionary):
                            required = tuple(sorted(placements.get(target.objgen, ())))
                            # Direct dictionaries at another key are distinct embedded
                            # occurrences, not references to a member of /Annots.
                        unsupported = not required or (
                            isinstance(target, pikepdf.Dictionary)
                            and target.get("/Subtype") == pikepdf.Name.Link
                        )
                    refs.append(
                        AnnotationReference(kind=kind, pages=required, unsupported=unsupported)
                    )
        try:
            required = article_pages(page, pages)
            if required:
                refs.append(AnnotationReference(kind="article thread", pages=required))
        except (_Unknown, ValueError, TypeError, pikepdf.PdfError):
            refs.append(AnnotationReference(kind="article thread", pages=(), unsupported=True))
        evidence.append(tuple(refs))
    return tuple(evidence)
