"""Page geometry and hybrid page support across the operation matrix (#19)."""

import io

import pikepdf
import pytest
from pikepdf import Array, Dictionary, Name
from PIL import Image

from tests.support_matrix_helpers import (
    OPERATIONS,
    Occurrence,
    assert_outputs,
    assert_pages,
    identity_pdf,
    prepare,
    removed,
    scan_pdf,
)


def boxes(pdf, offset=0):
    for index, page in enumerate(pdf.pages):
        n = index + offset
        for key, margin in (("/CropBox", 4), ("/BleedBox", 2), ("/TrimBox", 6), ("/ArtBox", 8)):
            m = margin + n
            page.obj[key] = Array([m, m, 200 - m, 300 - m])


def inherited(pdf, offset=0):
    parent = pdf.pages[0].obj.Parent
    parent.MediaBox = Array([0, 0, 200, 300])
    parent.CropBox = Array([5 + offset, 5, 195, 295])
    parent.Rotate = 90
    for page in pdf.pages:
        for key in ("/MediaBox", "/CropBox", "/Rotate"):
            if key in page.obj:
                del page.obj[key]
    pdf.pages[1].obj.CropBox = Array([10 + offset, 12, 180, 280])


def rotations(pdf, offset=0):
    for index, page in enumerate(pdf.pages):
        page.obj.Rotate = (index * 90 + offset * 90) % 360


def user_unit(pdf, offset=0):
    # On every page, so that no operation is left without a page that carries it.
    for index, page in enumerate(pdf.pages):
        page.obj.UserUnit = 2 + (index + offset) % 2


def hybrid(pdf, offset=0, *, invisible):
    for index, page in enumerate(pdf.pages):
        image = Image.new("L", (40, 40), 255)
        image.paste(0, (3 + index * 4, 5 + offset, 14 + index * 4, 18 + offset))
        data = io.BytesIO()
        image.save(data, format="JPEG")
        stream = pdf.make_stream(data.getvalue())
        stream.Type, stream.Subtype = Name.XObject, Name.Image
        stream.Width, stream.Height = image.size
        stream.ColorSpace, stream.BitsPerComponent = Name.DeviceGray, 8
        stream.Filter = Name.DCTDecode
        page.obj.Resources.XObject = Dictionary(Im=pdf.make_indirect(stream))
        original = page.obj.Contents.read_bytes()
        if invisible:
            original = original.replace(b"BT /F1", b"BT 3 Tr /F1")
            matrix = b"200 0 0 300 0 0"
        else:
            matrix = b"150 0 0 220 20 30"
        page.obj.Contents = pdf.make_stream(b"q " + matrix + b" cm /Im Do Q\n" + original)


def change(feature, offset=0):
    if feature == "hybrid-invisible":
        return lambda pdf: hybrid(pdf, offset, invisible=True)
    if feature == "hybrid-partial":
        return lambda pdf: hybrid(pdf, offset, invisible=False)
    return lambda pdf: {
        "boxes": boxes,
        "inherited": inherited,
        "rotate": rotations,
        "unit": user_unit,
    }[feature](pdf, offset)


def test_distinct_box_fixture_detects_swapped_pages(tmp_path):
    source = identity_pdf(tmp_path / "source.pdf", change=change("boxes"))
    damaged = tmp_path / "swapped.pdf"
    with pikepdf.open(source) as pdf:
        pdf.pages.insert(0, pdf.pages[1])
        del pdf.pages[2]
        pdf.save(damaged)
    with pytest.raises(AssertionError):
        assert_pages(damaged, [Occurrence(0, i) for i in (1, 2, 3)], [source])


def assert_feature(prepared, sources, output, feature):
    for name, occurrences in zip(prepared.files, prepared.pages, strict=True):
        with pikepdf.open(output / name) as result:
            for page, occurrence in zip(result.pages, occurrences, strict=True):
                with pikepdf.open(sources[occurrence.source]) as original:
                    source = original.pages[occurrence.page - 1]
                    if feature in ("boxes", "inherited"):
                        keys = (
                            ("/CropBox", "/BleedBox", "/TrimBox", "/ArtBox")
                            if feature == "boxes"
                            else ("/MediaBox", "/CropBox")
                        )
                        for key in keys:

                            def effective(obj, key=key):
                                while key not in obj:
                                    obj = obj.Parent
                                return tuple(obj[key])

                            assert effective(page.obj) == effective(source.obj)
                    elif feature == "rotate":
                        assert (
                            int(page.obj.get("/Rotate", 0)) % 360
                            == (int(source.obj.get("/Rotate", 0)) + occurrence.turned) % 360
                        )
                    elif feature == "unit":
                        assert int(page.obj.get("/UserUnit", 1)) == int(
                            source.obj.get("/UserUnit", 1)
                        )
                    else:
                        assert (
                            page.obj.Resources.XObject.Im.read_raw_bytes()
                            == source.obj.Resources.XObject.Im.read_raw_bytes()
                        )
                        content = (
                            page.obj.Contents.read_bytes()
                            if isinstance(page.obj.Contents, pikepdf.Stream)
                            else b"".join(s.read_bytes() for s in page.obj.Contents)
                        )
                        assert (b"3 Tr" in content) == (feature == "hybrid-invisible")


@pytest.mark.parametrize(
    "feature", ["boxes", "inherited", "rotate", "unit", "hybrid-invisible", "hybrid-partial"]
)
@pytest.mark.parametrize("operation", OPERATIONS[:-1])
def test_geometry_and_hybrid_preserved(tmp_path, feature, operation):
    count = 4 if feature == "rotate" else 3
    sources = [identity_pdf(tmp_path / "first.pdf", count, change=change(feature))]
    if operation == "merge":
        sources.append(
            identity_pdf(tmp_path / "second.pdf", count, label="OTHER", change=change(feature, 1))
        )
    before = [path.read_bytes() for path in sources]
    prepared = prepare(operation, sources)
    output = tmp_path / "run"
    prepared.apply(output)
    assert_outputs(prepared, sources, output)
    assert_feature(prepared, sources, output, feature)
    assert removed(output) == set()
    assert [path.read_bytes() for path in sources] == before


def test_deskew_preserves_page_specific_crop_boxes(tmp_path):
    source = scan_pdf(tmp_path / "scan.pdf", change=boxes)
    before = source.read_bytes()
    prepared = prepare("deskew", [source])
    output = tmp_path / "run"
    prepared.apply(output)
    assert_outputs(prepared, [source], output)
    assert_feature(prepared, [source], output, "boxes")
    assert removed(output) == set()
    assert source.read_bytes() == before


@pytest.mark.parametrize("feature", ["rotate", "unit", "hybrid-invisible", "hybrid-partial"])
def test_deskew_keeps_rotated_scaled_and_hybrid_pages(tmp_path, feature):
    if feature.startswith("hybrid"):
        source = identity_pdf(tmp_path / "source.pdf", change=change(feature))
    else:

        def set_feature(pdf):
            pdf.pages[0].obj["/Rotate" if feature == "rotate" else "/UserUnit"] = (
                90 if feature == "rotate" else 2
            )

        source = scan_pdf(tmp_path / "source.pdf", change=set_feature)
    output = tmp_path / "run"
    before = source.read_bytes()
    prepared = prepare("deskew", [source])
    prepared.apply(output)
    assert_outputs(prepared, [source], output)
    assert_feature(prepared, [source], output, feature)
    assert removed(output) == set()
    assert source.read_bytes() == before
