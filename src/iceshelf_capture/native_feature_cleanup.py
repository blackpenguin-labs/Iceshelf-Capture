"""Child-only composition: link remapping, outline rebuild, and dangling tag cleanup."""

import pikepdf

from iceshelf_capture.errors import output_invalid
from iceshelf_capture.models_features import FeatureRemoval
from iceshelf_capture.native_features import _array, _dict, _TraversalLimit
from iceshelf_capture.native_form_write import write_form
from iceshelf_capture.native_link_rewrite import rewrite_named_destinations
from iceshelf_capture.native_optional_content_write import write_optional_content
from iceshelf_capture.native_outline import destination_resolver, outline_items
from iceshelf_capture.native_outline_write import write_outline
from iceshelf_capture.native_pdf_details import (
    destinations,
    link_targets,
    page_index,
    preserve_geometry,
)
from iceshelf_capture.outline_planning import plan_outline


def compose_pages(derivative, pdfs, mappings, output_file, deskewed=frozenset()):
    """mappings contains (input index, 1-based source page, absolute rotation).

    deskewed holds the (input index, source page) pairs that are deskewed afterwards.
    """
    indices = [page_index(pdf) for pdf in pdfs]
    # Only inputs that actually appear in this output need a resolver.
    used = {i for i, _, _ in mappings}
    resolvers = {i: destination_resolver(pdfs[i]) for i in sorted(used)}
    targets = {}
    for input_index, number, rotation in mappings:
        source = pdfs[input_index].pages[number - 1]
        derivative.pages.append(source)
        page = derivative.pages[-1]
        page.rotate(rotation, relative=False)
        preserve_geometry(source, page)
        targets.setdefault((input_index, number), page.obj)
    removed = {}
    untagged = set()
    seen, owners, shared = set(), {}, []
    for output_number, (input_index, number, _) in enumerate(mappings, 1):
        source = pdfs[input_index].pages[number - 1]
        page = derivative.pages[output_number - 1]
        if _untag(page.obj):
            untagged.add(input_index)
        originals = _array(source.obj.get("/Annots"))
        annotations = _array(page.obj.get("/Annots"))
        if len(originals) != len(annotations):
            raise output_invalid("annotation_copy")
        kept = []
        for original, annotation in zip(originals, annotations, strict=True):
            original, annotation = _dict(original), _dict(annotation)
            if _untag(annotation):
                untagged.add(input_index)
            if original.get("/Subtype") == pikepdf.Name.Link:
                source_targets = link_targets(
                    original, indices[input_index], resolvers[input_index]
                )
                if any((input_index, n) not in targets for n in source_targets):
                    removed.setdefault(input_index, set()).add(output_number)
                    continue
                try:
                    rewrite_named_destinations(annotation, resolvers[input_index])
                    copied = tuple(destinations(annotation))
                except _TraversalLimit:
                    raise output_invalid("annotation_copy") from None
                if len(copied) != len(source_targets):
                    raise output_invalid("annotation_copy")
                for dest, n in zip(copied, source_targets, strict=True):
                    dest[0] = targets[input_index, n]
            kept.append(annotation)
        repeated = (input_index, number) in seen
        seen.add((input_index, number))
        kept = _own_annotations(derivative, page.obj, kept, owners, shared, repeated)
        if "/Annots" in page.obj:
            page.obj["/Annots"] = pikepdf.Array(kept)
    _own_popups(derivative, shared)
    lost = _compose_outline(derivative, pdfs, resolvers, mappings)
    write_optional_content(derivative, pdfs, [(i, n) for i, n, _ in mappings])
    forms = write_form(
        derivative, pdfs, [(i, n) for i, n, _ in mappings], output_file, resolvers, deskewed
    )
    tags = tuple(
        FeatureRemoval(feature="structure_tree", input_index=i, output_file=output_file)
        for i in sorted(untagged)
    )
    outline = tuple(
        FeatureRemoval(feature="outline_items", input_index=i, output_file=output_file)
        for i in sorted(lost)
    )
    return (
        tags
        + outline
        + forms
        + tuple(
            FeatureRemoval(
                feature="dead_links",
                input_index=i,
                output_file=output_file,
                output_pages=tuple(sorted(pages)),
            )
            for i, pages in sorted(removed.items())
        )
    )


def _own_annotations(derivative, page, annotations, owners, shared, repeated):
    """Copy what an earlier page of the output already lists: no annotation has two pages.

    qpdf copies a repeated page shallowly: its /Annots lists the objects of the first
    occurrence. Two source pages may also list one object. Each copy names its own page in
    /P, and a note, its popup, and its replies refer to the copies of each other. Widgets stay
    as they are; a page with form fields is never repeated.

    owners maps each listed object to the first page that lists it; shared collects every
    original that was copied and its copies, each with its page.
    """
    copies, owned = {}, []
    for annotation in annotations:
        identity = annotation.objgen
        if annotation.get("/Subtype") == pikepdf.Name.Widget:
            owned.append(annotation)
            continue
        owner = page if identity == (0, 0) else owners.setdefault(identity, page)
        if not repeated and owner.objgen == page.objgen:
            owned.append(annotation)
            continue
        if "/P" in annotation and owner.objgen != page.objgen:
            annotation["/P"] = owner
        copy = derivative.make_indirect(pikepdf.Dictionary(annotation))
        copy["/P"] = page
        if identity != (0, 0):
            copies[identity] = copy
            shared += [(owner, annotation), (page, copy)]
        owned.append(copy)
    for annotation in owned if copies else ():
        for key in ("/Popup", "/Parent", "/IRT"):
            target = copies.get(getattr(annotation.get(key), "objgen", None))
            if target is not None:
                annotation[key] = target
    return owned


def _own_popups(derivative, shared):
    """A note on several pages whose popup only one of them lists: each note gets its popup.

    The popup leads back to one note. Every other note gets a copy on its own page, without
    the actions that PDF does not give a popup: form evidence counts them once, on their page.
    """
    taken = set()
    for page, note in shared:
        popup = note.get("/Popup")
        parent = popup.get("/Parent") if isinstance(popup, pikepdf.Dictionary) else None
        if getattr(parent, "objgen", note.objgen) == note.objgen or note.objgen in taken:
            continue
        taken.add(note.objgen)
        copy = derivative.make_indirect(pikepdf.Dictionary(popup))
        for key in ("/A", "/AA"):
            if key in copy:
                del copy[key]
        copy["/P"], copy["/Parent"], note["/Popup"] = page, note, copy
        page["/Annots"].append(copy)


def _compose_outline(derivative, pdfs, resolvers, mappings):
    """Rebuild the planned outline after every page is appended; return inputs with losses."""
    outlines = [
        outline_items(pdf, resolvers[i]) if i in resolvers else () for i, pdf in enumerate(pdfs)
    ]
    plan = plan_outline(outlines, [(i, n) for i, n, _ in mappings])
    write_outline(derivative, plan.entries)
    return plan.lost


def _untag(obj):
    removed = False
    for key in ("/StructParents", "/StructParent"):
        if key in obj:
            del obj[key]
            removed = True
    return removed
