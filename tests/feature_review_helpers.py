"""Adversarial but synthetic feature graphs for the #19 review regressions."""

import base64
import io

import pikepdf
from pikepdf import Array, Dictionary, Name, String


def review_pdf(path, variant):
    with pikepdf.Pdf.new() as pdf:
        pdf.add_blank_page()
        page = pdf.pages[0].obj
        if variant.startswith("signature_") or variant.startswith("parent_"):
            widget = pdf.make_indirect(Dictionary(Subtype=Name.Widget))
            parent = pdf.make_indirect(Dictionary())
            widget.Parent = parent
            page.Annots = Array([widget])
            if variant == "signature_parent":
                parent.FT = Name.Sig
            elif variant == "signature_parent_value":
                parent.V = Dictionary(Type=Name.Sig)
            elif variant == "signature_widget_value":
                widget.V = Dictionary(Type=Name.Sig)
            elif variant in ("signature_field_value", "signature_field_parent"):
                # The field is reachable, but its parent is outside /Fields.
                page.Annots = Array()
                pdf.Root.AcroForm = Dictionary(Fields=Array([widget]))
                if variant == "signature_field_value":
                    widget.V = Dictionary(Type=Name.Sig)
                else:
                    parent.FT = Name.Sig
            elif variant == "parent_cycle":
                parent.Parent = widget
            elif variant == "parent_deep":
                for _ in range(35):
                    child = pdf.make_indirect(Dictionary())
                    parent.Parent = child
                    parent = child
            elif variant == "parent_plain":
                parent.FT = Name.Tx
            elif variant == "signature_empty_form":
                parent.FT = Name.Sig
                pdf.Root.AcroForm = Dictionary(Fields=Array())
            else:
                raise AssertionError(variant)
        elif variant.startswith("action_"):
            action = pdf.make_indirect(Dictionary(S=Name.URI, URI=String("https://example.test")))
            page.Annots = Array([Dictionary(Subtype=Name.Link, A=action)])
            target = Dictionary(S=Name.GoTo, D=Name.Target)
            if variant == "action_dict":
                action.Next = target
            elif variant == "action_array":
                action.Next = Array([Dictionary(S=Name.URI), target])
            elif variant == "action_nested":
                action.Next = Array([Dictionary(Next=Array([Dictionary(Next=target)]))])
            elif variant == "action_array_dest":
                action.Next = Dictionary(S=Name.GoTo, D=Array([page, Name.Fit]))
            elif variant == "action_deep":
                for _ in range(35):
                    child = pdf.make_indirect(Dictionary(S=Name.URI))
                    action.Next = child
                    action = child
            elif variant == "action_many":
                action.Next = Array([Dictionary(S=Name.URI) for _ in range(4100)])
            elif variant == "action_cycle":
                action.Next = Array([action, target])
            elif variant == "action_plain_cycle":
                action.Next = action
            else:
                raise AssertionError(variant)
        elif variant.startswith("oc_"):
            form = pdf.make_stream(b"")
            form.Subtype = Name.Form
            page.Resources = Dictionary(XObject=Dictionary(Form=form))
            if variant in ("oc_form", "oc_image"):
                form.Subtype = Name.Image if variant == "oc_image" else Name.Form
                form.OC = Dictionary(Type=Name.OCG)
            elif variant in ("oc_nested", "oc_deep", "oc_plain_nested"):
                for _ in range(35 if variant == "oc_deep" else 3):
                    child = pdf.make_stream(b"")
                    child.Subtype = Name.Form
                    form.Resources = Dictionary(XObject=Dictionary(Child=child))
                    form = child
                if variant == "oc_nested":
                    form.Resources = Dictionary(
                        Properties=Dictionary(Layer=Dictionary(Type=Name.OCG))
                    )
            elif variant == "oc_many":
                form.Resources = Dictionary(
                    XObject=Dictionary({f"/F{i}": pdf.make_stream(b"") for i in range(4100)})
                )
            elif variant == "oc_cycle":
                form.Resources = Dictionary(XObject=Dictionary(Self=form))
            else:
                raise AssertionError(variant)
        elif variant.startswith("xmp_"):
            stream = pdf.make_stream(b"<synthetic/>")
            pdf.Root.Metadata = stream
            if variant == "xmp_ascii85":
                stream.write(base64.a85encode(b"<synthetic/>") + b"~>", filter=Name.ASCII85Decode)
            elif variant == "xmp_two_filters":
                stream.write(b"invalid", filter=Array([Name.ASCII85Decode, Name.FlateDecode]))
            elif variant == "xmp_corrupt_flate":
                stream.write(b"not a zlib stream", filter=Name.FlateDecode)
            elif variant in ("xmp_encoded_large", "xmp_decoded_large"):
                stream.write(b" " * (1024 * 1024 + 1))
            elif variant == "xmp_array_flate":
                import zlib

                stream.write(zlib.compress(b"<synthetic/>"), filter=Array([Name.FlateDecode]))
            elif variant != "xmp_bad_length":
                raise AssertionError(variant)
        elif variant == "annots_indirect":
            page.Annots = pdf.make_indirect(Array([Dictionary(Subtype=Name.Widget, FT=Name.Sig)]))
        elif variant == "annots_null":
            page.Annots = Name.Null
        else:
            raise AssertionError(variant)
        output = io.BytesIO()
        pdf.save(
            output,
            fix_metadata_version=False,
            compress_streams=variant not in ("xmp_encoded_large", "xmp_ascii85"),
            stream_decode_level=pikepdf.StreamDecodeLevel.none,
        )
        data = output.getvalue()
    if variant == "annots_null":
        # pikepdf's dictionary setter forbids null; retain all xref byte offsets.
        data = data.replace(b"/Annots /Null", b"/Annots null ")
    path.write_bytes(data)
    return path
