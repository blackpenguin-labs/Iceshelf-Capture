"""Complete resource reachability, bounded extraction, and default-state normalization."""

import pikepdf
import pytest
from pikepdf import Array, Dictionary, Name

from iceshelf_capture.native_feature_cleanup import compose_pages
from iceshelf_capture.native_features import _optional_content
from iceshelf_capture.native_optional_content import optional_content
from iceshelf_capture.optional_content_planning import plan_optional_content
from tests.optional_content_helpers import layered_pdf


@pytest.mark.parametrize("base", ["/ON", "/OFF"])
def test_evaluated_default_and_configuration_evidence(tmp_path, base):
    path = layered_pdf(tmp_path / "layers.pdf", base=base)
    with pikepdf.open(path) as pdf:
        evidence = optional_content(pdf)
        assert [g.visible for g in evidence.groups] == [True, False]
        assert evidence.pages[0].groups == (0, 1)
        assert "Layers" in evidence.config.order and "Nested" in evidence.config.order
        assert '"group":1' in evidence.config.locked
        assert '"/Event"' in evidence.config.automatic
        assert all(g.usage_digest for g in evidence.groups)


def test_duplicate_catalog_entries_and_implicit_as_groups_are_projected(tmp_path):
    path = layered_pdf(tmp_path / "layers.pdf")
    with pikepdf.open(path) as pdf:
        props = pdf.Root.OCProperties
        props.OCGs.append(props.OCGs[1])
        props.OCGs[1].Intent = Array([Name.View, Name.Design])
        props.D.ListMode = Name.VisiblePages
        del props.D.AS[0].OCGs
        # The selected page references only the hidden group; the visible group is filtered.
        del pdf.pages[0].Resources.Properties.On
        pdf.pages[0].Contents = pdf.make_stream(b"/OC /Off BDC 1 0 0 rg 50 10 20 20 re f EMC")
        source = optional_content(pdf)
        assert len(source.groups) == 2
        with pikepdf.new() as output:
            compose_pages(output, [pdf], [(0, 1, 0)], "result.pdf")
            assert len(output.Root.OCProperties.OCGs) == 1
            assert len(output.Root.OCProperties.D.AS[0].OCGs) == 1
            assert len(output.Root.OCProperties.D.OFF) == 1
            assert output.Root.OCProperties.D.ListMode == Name.VisiblePages
            assert optional_content(output) == plan_optional_content([source], [(0, 1)]).evidence


@pytest.mark.parametrize("policy", [Name.AllOn, Name.AnyOn, Name.AllOff, Name.AnyOff])
@pytest.mark.parametrize("expression", [False, True])
def test_membership_policies_and_visibility_expression_digest(tmp_path, policy, expression):
    path = layered_pdf(tmp_path / "layers.pdf")
    with pikepdf.open(path) as pdf:
        group = pdf.Root.OCProperties.OCGs[1]
        member = Dictionary(
            Type=Name.OCMD, OCGs=Array([group]), P=policy, VE=Array([Name.Not, group])
        )
        if not expression:
            del member.VE
        pdf.pages[0].Resources.Properties.Off = member
        original = optional_content(pdf)
        with pikepdf.new() as output:
            compose_pages(output, [pdf], [(0, 1, 0)], "result.pdf")
            assert optional_content(output) == plan_optional_content([original], [(0, 1)]).evidence
        member.VE = Array([Name.Or, group])
        assert optional_content(pdf).pages[0].memberships != original.pages[0].memberships


@pytest.mark.parametrize(
    "location", ["form", "appearance", "pattern", "shading", "type3", "annotation", "xobject"]
)
@pytest.mark.parametrize("membership", [False, True, "ve_only"])
def test_complete_reachability(tmp_path, location, membership):
    path = layered_pdf(tmp_path / "layers.pdf")
    with pikepdf.open(path) as pdf:
        group = pdf.Root.OCProperties.OCGs[1]
        oc = group
        if membership:
            oc = pdf.make_indirect(
                Dictionary(
                    Type=Name.OCMD,
                    OCGs=Array() if membership == "ve_only" else Array([group]),
                    P=Name.AllOff,
                    VE=Array([Name.Or, group, Array([Name.Not, group])]),
                )
            )
        page = pdf.pages[0]
        page.Resources = Dictionary()
        stream = pdf.make_stream(b"")
        stream.Subtype = Name.Form
        stream.Resources = Dictionary(Properties=Dictionary(Layer=oc))
        if location == "form":
            outer = pdf.make_stream(b"")
            outer.Subtype = Name.Form
            outer.Resources = Dictionary(XObject=Dictionary(Inner=stream))
            page.Resources.XObject = Dictionary(Outer=outer)
        elif location == "appearance":
            page.Annots = Array(
                [
                    Dictionary(
                        Subtype=Name.Stamp,
                        AP=Dictionary(N=Dictionary(StateA=stream), R=stream, D=stream),
                    )
                ]
            )
        elif location in ("pattern", "shading"):
            page.Resources["/Pattern" if location == "pattern" else "/Shading"] = Dictionary(
                Only=stream
            )
        elif location == "type3":
            page.Resources.Font = Dictionary(
                F=Dictionary(
                    Subtype=Name.Type3,
                    Resources=Dictionary(Properties=Dictionary(Layer=oc)),
                    CharProcs=Dictionary(Glyph=stream),
                )
            )
        elif location == "annotation":
            page.Annots = Array([Dictionary(Subtype=Name.Text, OC=oc)])
        else:
            stream.Resources = Dictionary()
            stream.OC = oc
            page.Resources.XObject = Dictionary(Only=stream)
        evidence = optional_content(pdf)
        assert evidence is not None
        assert evidence.pages[0].groups == (1,)
        assert bool(evidence.pages[0].memberships) == bool(membership)
        prefixes = {
            "form": (
                "/Resources",
                "/XObject",
                "/Outer",
                "/Resources",
                "/XObject",
                "/Inner",
                "/Resources",
                "/Properties",
                "/Layer",
            ),
            "appearance": (
                "/Annots",
                "0",
                "/AP",
                "/N",
                "/StateA",
                "/Resources",
                "/Properties",
                "/Layer",
            ),
            "pattern": ("/Resources", "/Pattern", "/Only", "/Resources", "/Properties", "/Layer"),
            "shading": ("/Resources", "/Shading", "/Only", "/Resources", "/Properties", "/Layer"),
            "type3": ("/Resources", "/Font", "/F", "/Resources", "/Properties", "/Layer"),
            "annotation": ("/Annots", "0", "/OC"),
            "xobject": ("/Resources", "/XObject", "/Only", "/OC"),
        }
        assert prefixes[location] in {site.path for site in evidence.pages[0].sites}
        assert len(evidence.pages[0].sites) == (
            3 if location == "appearance" else 2 if location == "type3" else 1
        )
        assert all(
            (site.group, site.membership) == ((None, 0) if membership else (1, None))
            for site in evidence.pages[0].sites
        )
        assert _optional_content(page.resources) or _optional_content(page.Annots)
        with pikepdf.new() as output:
            compose_pages(output, [pdf], [(0, 1, 0)], "result.pdf")
            expected = plan_optional_content([evidence], [(0, 1)]).evidence
            assert optional_content(output) == expected
            assert len(output.Root.OCProperties.OCGs) == 1


@pytest.mark.parametrize(
    "variant",
    [
        "missing",
        "malformed",
        "unlisted",
        "unchanged",
        "overlap",
        "ve",
        "cycle",
        "wide",
        "order",
        "radio",
        "locked",
        "automatic",
    ],
)
def test_ambiguous_or_bounded_extraction_rejects(tmp_path, variant):
    path = layered_pdf(tmp_path / "layers.pdf")
    with pikepdf.open(path) as pdf:
        props = pdf.Root.OCProperties
        if variant == "missing":
            del pdf.Root.OCProperties
        elif variant == "malformed":
            props.D = Name.Invalid
        elif variant == "unlisted":
            props.OCGs = Array([props.OCGs[0]])
        elif variant == "unchanged":
            props.D.BaseState = Name.Unchanged
        elif variant == "overlap":
            props.D.ON = Array([props.OCGs[1]])
        elif variant == "ve":
            pdf.pages[0].Resources.Properties.Bad = Dictionary(
                Type=Name.OCMD, VE=Array([Name.Invalid])
            )
        elif variant == "order":
            props.D.Order = Array([42])
        elif variant == "radio":
            props.D.RBGroups = Array([Name.Invalid])
        elif variant == "locked":
            props.D.Locked = Array([Name.Invalid])
        elif variant == "automatic":
            props.D.AS[0].Category = Name.Invalid
        elif variant == "cycle":
            cyclic = pdf.make_indirect(Array())
            cyclic.append(cyclic)
            props.D.Order = cyclic
        else:
            pdf.pages[0].Resources.XObject = Dictionary(
                {f"/X{k}": pdf.make_stream(b"") for k in range(4100)}
            )
        assert optional_content(pdf) is None
