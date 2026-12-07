"""Raw page-tree evidence must survive qpdf's page repairs (#159)."""

import io

import pikepdf
import pytest
from test_deskew_annotations import annotated_source, checked_source, layout, rebound_plan

from iceshelf_capture import limits
from iceshelf_capture.batch_compose import create_batch_plan
from iceshelf_capture.errors import DeskewRejectedError, IsolationError
from iceshelf_capture.native_ops import _open, wrap_deskew
from iceshelf_capture.worker_protocol import WorkerRequest
from iceshelf_capture.worker_runner import run_worker, staged_batch_job


def raw_pdf(objects):
    data = b"%PDF-1.7\n"
    offsets = [0]
    for number, obj in enumerate(objects, 1):
        offsets.append(len(data))
        data += f"{number} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(data)
    data += f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode()
    data += b"".join(f"{offset:010} 00000 n \n".encode() for offset in offsets[1:])
    return (
        data
        + (f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n").encode()
    )


def tree_source(tmp_path, structure, annots):
    page_type = {"typeless": b"", "wrong_type": b"/Type /Pagx"}.get(structure, b"/Type /Page")
    page = (
        b"<< " + page_type + b" /Parent 2 0 R /MediaBox [0 0 240 320] /Resources <<>> "
        b"/Annots " + annots + b" >>"
    )
    kids = page if structure == "direct" else b"3 0 R"
    if structure == "shared":
        kids += b" 3 0 R"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Count "
        + (b"2" if structure == "shared" else b"1")
        + b" /Kids ["
        + kids
        + b"] >>",
        page if structure != "direct" else b"null",
    ]
    source = tmp_path / "tree.pdf"
    source.write_bytes(raw_pdf(objects))
    return source


@pytest.mark.parametrize("annots", [b"0", b"<<>>", b"()"])
@pytest.mark.parametrize("structure", ["typeless", "wrong_type", "direct", "shared"])
def test_raw_tree_compose_rejects(tmp_path, structure, annots):
    source = tree_source(tmp_path, structure, annots)
    selected = layout("1:1~2.50", "1:2~2.50") if structure == "shared" else layout()
    with pytest.raises(DeskewRejectedError) as caught:
        create_batch_plan([source], selected)
    assert [r.reason for r in caught.value.rejected] == ["annotations"] * (
        2 if structure == "shared" else 1
    )


@pytest.mark.parametrize("structure", ["typeless", "wrong_type", "direct", "shared"])
@pytest.mark.parametrize("annots", [b"0", b"<<>>", b"()"])
def test_raw_tree_verify_rejects(tmp_path, structure, annots):
    source = tree_source(tmp_path, structure, annots)
    selected = layout("1:1~2.50", "1:2~2.50") if structure == "shared" else layout()
    if structure == "shared":
        selected = layout("1:1", "1:2~2.50")  # Exercise the repaired second position alone.
    plan = rebound_plan(source, selected, 4)
    with _open(source.read_bytes()) as pdf:
        for index, page in enumerate(pdf.pages):
            if structure != "shared" or index == 1:
                wrap_deskew(pdf, page, 2.5)
        buffer = io.BytesIO()
        pdf.save(buffer)
    with staged_batch_job((source.read_bytes(), buffer.getvalue()), 0) as (paths, _):
        with pytest.raises(IsolationError, match="OUTPUT_INVALID"):
            run_worker(
                WorkerRequest(
                    operation="deskew_verify",
                    input_path=str(paths[0]),
                    input_paths=tuple(map(str, paths)),
                    batch_plan=plan,
                    mode=limits.DEFAULT_MODE,
                ),
                mode=limits.DEFAULT_MODE,
                limits=limits.DEFAULT_LIMITS,
            )


@pytest.mark.parametrize("box", [[0, 0, 0, 0], [100, 100, 0, 0]])
def test_annotations_precede_invalid_crop(tmp_path, box):
    original = annotated_source(tmp_path, "Link")
    source = tmp_path / "crop.pdf"
    with pikepdf.open(original) as pdf:
        pdf.pages[0].obj.CropBox = box
        pdf.save(source)
    with pytest.raises(DeskewRejectedError) as caught:
        create_batch_plan([source], layout())
    assert [r.reason for r in caught.value.rejected] == ["annotations"]
    assert checked_source(source).pages[0].reason == "annotations"


def test_object_stream_annotations(tmp_path):
    # The compressed page dictionary is resolved only by following the page tree.
    page = b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 240 320] /Annots 0 >>"
    stream = b"3 0 " + page
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
        b"null",
        f"<< /Type /ObjStm /N 1 /First 4 /Length {len(stream)} >>\nstream\n".encode()
        + stream
        + b"\nendstream",
    ]
    # Replace the classic xref with a stream containing a type-2 entry for object 3.
    data = raw_pdf(objects)
    start = data.index(b"xref\n")
    offsets = [data.index(f"{n} 0 obj\n".encode()) for n in range(1, 5)]
    entries = [
        (0, 0, 65535),
        (1, offsets[0], 0),
        (1, offsets[1], 0),
        (2, 4, 0),
        (1, offsets[3], 0),
        (1, start, 0),
    ]
    xref = b"".join(
        bytes([kind]) + a.to_bytes(4, "big") + b.to_bytes(2, "big") for kind, a, b in entries
    )
    data = (
        data[:start]
        + (
            f"5 0 obj\n<< /Type /XRef /Size 6 /Root 1 0 R /W [1 4 2] "
            f"/Length {len(xref)} >>\nstream\n"
        ).encode()
        + xref
        + b"\nendstream\nendobj\n"
        + f"startxref\n{start}\n%%EOF\n".encode()
    )
    with pikepdf.open(io.BytesIO(data), inherit_page_attributes=False) as pdf:
        assert pdf.Root.Pages.Kids[0].Annots == 0
        assert not pdf.get_warnings()
    source = tmp_path / "compressed.pdf"
    source.write_bytes(data)
    with pytest.raises(DeskewRejectedError) as caught:
        create_batch_plan([source], layout())
    assert caught.value.rejected[0].reason == "annotations"


def test_damaged_unreferenced_input_control(tmp_path):
    from deskew_fixtures import center_block, image_page

    scan = tmp_path / "scan.pdf"
    scan.write_bytes(image_page(center_block))
    other = tree_source(tmp_path, "typeless", b"[]")
    # Valid xref location but an object that cannot be parsed. Opening/inventory
    # does not resolve it; scanning pdf.objects does.
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 240 320] /Resources <<>> >>",
        b"<< /Broken (unterminated",
    ]
    data = raw_pdf(objects)
    with _open(data) as pdf:
        assert len(pdf.pages) == 1
        assert not pdf.get_warnings()
        list(pdf.objects)
        assert pdf.get_warnings()  # qpdf tolerates this damage with warnings.
    other.write_bytes(data)
    plan = create_batch_plan([scan, other], layout("1:1~2.50", "2:1"))
    assert plan.outputs[0].pages[0].deskew_degrees == 2.5


@pytest.mark.parametrize("failure", ["nodes", "depth", "count", "cycle", "non_dictionary"])
def test_raw_walk_fails_closed(tmp_path, monkeypatch, failure):
    from iceshelf_capture import native_deskew_annotations as gate

    source = tree_source(tmp_path, "typeless", b"[]")
    data = source.read_bytes()
    assert gate.annotated_pages(data, 1) == (False,)
    if failure == "nodes":
        monkeypatch.setattr(gate, "MAX_NODES", 2)
    elif failure == "depth":
        monkeypatch.setattr(gate, "MAX_TREE_DEPTH", 1)
    elif failure == "count":
        assert gate.annotated_pages(data, 2) == (True, True)
        return
    else:
        data = raw_pdf(
            [
                b"<< /Type /Catalog /Pages 2 0 R >>",
                b"<< /Type /Pages /Count 1 /Kids ["
                + (b"2 0 R" if failure == "cycle" else b"7")
                + b"] >>",
            ]
        )
    assert gate.annotated_pages(data, 1) == (True,)


def test_raw_walk_preserves_positions(tmp_path):
    from iceshelf_capture.native_deskew_annotations import annotated_pages

    source = tree_source(tmp_path, "shared", b"0")
    assert annotated_pages(source.read_bytes(), 2) == (True, True)
    source = tree_source(tmp_path, "shared", b"[]")
    assert annotated_pages(source.read_bytes(), 2) == (False, False)


@pytest.mark.parametrize("expected", [(False, True), (True, False)])
def test_raw_walk_distinct_page_positions(expected):
    from iceshelf_capture.native_deskew_annotations import annotated_pages

    data = raw_pdf(
        [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Count 2 /Kids [3 0 R 4 0 R] >>",
            *(
                b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 "
                + str(width).encode()
                + b" 320] /Annots "
                + (b"0" if annotated else b"[]")
                + b" >>"
                for width, annotated in zip((240, 480), expected, strict=True)
            ),
        ]
    )
    result = annotated_pages(data, 2)
    assert result == expected
    # qpdf removes /Annots 0 when normalizing pages; widths retain page identity.
    annotated_width = 240 if expected[0] else 480
    with pikepdf.open(io.BytesIO(data)) as pdf:
        for annotated, page in zip(result, pdf.pages, strict=True):
            assert annotated == (page.obj.MediaBox[2] == annotated_width)


def test_only_deskewed_inputs_are_walked(monkeypatch):
    from types import SimpleNamespace

    from iceshelf_capture import native_deskew

    calls = []
    monkeypatch.setattr(
        native_deskew, "annotated_pages", lambda data, count: calls.append(data) or (False,)
    )
    resolved = [
        [
            SimpleNamespace(input_index=0, deskew_degrees=2.5),
            SimpleNamespace(input_index=1, deskew_degrees=0),
        ]
    ]
    result = native_deskew._annotation_evidence(
        [b"deskewed", b"untouched"], [SimpleNamespace(pages=[None]), None], resolved
    )
    assert calls == [b"deskewed"]
    assert result == {0: (False,)}
