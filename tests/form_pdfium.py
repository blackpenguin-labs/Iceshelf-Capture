"""PDFium (pypdfium2 form API) as the independent reader of synthetic AcroForm outputs."""

import ctypes

import pypdfium2 as pdfium
import pypdfium2.raw as raw


def _wide(call, *args) -> str:
    """A UTF-16LE text getter of the form API: size query first, then the filled buffer."""
    size = call(*args, None, 0)
    buffer = ctypes.create_string_buffer(max(size, 2))
    call(*args, ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ushort)), size)
    return buffer.raw[: max(size - 2, 0)].decode("utf-16-le")


def read_form(path) -> list[list[tuple]]:
    """Per page, the widgets in annotation order as (full name, type, value, checked, flags).

    PDFium builds the field hierarchy itself, so full names, values, and check box or radio
    states are read independently of how the output hierarchy was written.
    """
    pages = []
    with pdfium.PdfDocument(path) as doc:
        doc.init_forms()
        env = doc.formenv.raw
        for number in range(len(doc)):
            page = doc[number]
            widgets = []
            for k in range(raw.FPDFPage_GetAnnotCount(page.raw)):
                annotation = raw.FPDFPage_GetAnnot(page.raw, k)
                if raw.FPDFAnnot_GetSubtype(annotation) == raw.FPDF_ANNOT_WIDGET:
                    widgets.append(
                        (
                            _wide(raw.FPDFAnnot_GetFormFieldName, env, annotation),
                            raw.FPDFAnnot_GetFormFieldType(env, annotation),
                            _wide(raw.FPDFAnnot_GetFormFieldValue, env, annotation),
                            bool(raw.FPDFAnnot_IsChecked(env, annotation)),
                            raw.FPDFAnnot_GetFormFieldFlags(env, annotation),
                        )
                    )
                raw.FPDFPage_CloseAnnot(annotation)
            page.close()
            pages.append(widgets)
    return pages


def render_page(path, number, *, scale=2):
    """The rendered page with the form fill environment, as a PIL image."""
    with pdfium.PdfDocument(path) as doc:
        doc.init_forms()
        page = doc[number]
        bitmap = page.render(scale=scale, may_draw_forms=True)
        image = bitmap.to_pil().convert("RGB")
        bitmap.close()
        page.close()
        return image
