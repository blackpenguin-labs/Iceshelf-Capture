"""Compare deskew pages against the permitted composition cleanup, not stale tags."""

import pikepdf

from iceshelf_capture.errors import CaptureError, output_invalid
from iceshelf_capture.form_planning import deskew_pages
from iceshelf_capture.native_feature_cleanup import compose_pages
from iceshelf_capture.native_textlayer_preservation import fingerprint


def expected_pdf(stack, sources, pages, file_name):
    from iceshelf_capture.native_ops import wrap_deskew

    pdf = stack.enter_context(pikepdf.Pdf.new())
    compose_pages(
        pdf,
        sources,
        tuple((i.input_index, i.source.page_number, i.rotation_after) for i in pages),
        file_name,
        deskew_pages(pages),
    )
    for item, page in zip(pages, pdf.pages, strict=True):
        if item.deskew_degrees:
            wrap_deskew(pdf, page, item.deskew_degrees, item.deskew_scale)
    return pdf


def _resolved_attribute(page, key):
    node = page.obj
    for _ in range(64):
        if key in node:
            return node[key]
        if "/Parent" not in node:
            return None
        node = node["/Parent"]
    raise CaptureError("PDF page tree exceeds the supported inheritance depth.")


def _resolved_rotation(page):
    value = _resolved_attribute(page, "/Rotate")
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != int(value):
        raise output_invalid("deskew_preservation")
    return int(value) % 360


def check_page_bound(expected, actual, original):
    if fingerprint(expected.obj, omit_contents=True) != fingerprint(actual.obj, omit_contents=True):
        raise output_invalid("deskew_preservation")
    if _resolved_rotation(expected) != _resolved_rotation(actual):
        raise output_invalid("deskew_preservation")
    # Keep the original resource-graph check independent of the composition used
    # to normalize permitted page/annotation cleanup for the dictionary comparison.
    if fingerprint(_resolved_attribute(original, "/Resources")) != fingerprint(
        _resolved_attribute(actual, "/Resources")
    ):
        raise output_invalid("deskew_preservation")
    for key in ("/MediaBox", "/CropBox", "/Resources"):
        if fingerprint(_resolved_attribute(expected, key)) != fingerprint(
            _resolved_attribute(actual, key)
        ):
            raise output_invalid("deskew_preservation")
