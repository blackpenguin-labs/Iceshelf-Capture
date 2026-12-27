"""A PDF value of the wrong type is a rejected input, not a failure of the worker.

QPDF opens such a file without repair, so the inventory meets the value. The promoter
quarantines a rejected input and goes on; a worker failure stops it by design.
"""

import pytest

from iceshelf_capture.core import inspect_pdf
from iceshelf_capture.errors import CaptureError, IsolationError
from iceshelf_capture.promote import Promoter

BOXES = ("CropBox", "BleedBox", "TrimBox", "ArtBox")


def raw_pdf(
    page: bytes = b"/Contents 4 0 R",
    *,
    parent: bytes = b"2 0 R",
    tree: bytes = b"",
    catalog: bytes = b"",
) -> bytes:
    """One page as written; object 4 is its content stream."""
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R " + catalog + b" >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 /MediaBox [0 0 200 300] " + tree + b" >>",
        b"<< /Type /Page /Parent " + parent + b" " + page + b" >>",
        b"<< /Length 13 >>\nstream\n0 0 m 1 1 l S\nendstream",
    ]
    out, offsets = bytearray(b"%PDF-1.7\n"), []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    xref = len(out)
    out += b"xref\n0 5\n0000000000 65535 f \n"
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<< /Size 5 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % xref
    return bytes(out)


def inventory(tmp_path, data):
    """The worker's inventory in this process, where an unclassified exception stays visible."""
    from iceshelf_capture import native_ops

    path = tmp_path / "input.pdf"
    path.write_bytes(data)
    return native_ops.inventory(str(path))


CONTENTS = {
    "array-null": b"[4 0 R null]",
    "array-integer": b"[4 0 R 5]",
    "array-dictionary": b"[4 0 R << /A 1 >>]",
    "array-missing-object": b"[4 0 R 99 0 R]",
    "array-in-array": b"[[4 0 R]]",
    "dictionary": b"<< /A 1 >>",
    "integer": b"5",
    "string": b"(x)",
    "name": b"/A",
}
BOX = {
    "names": b"[/A /A /A /A]",
    "strings": b"[(1) (1) (1) (1)]",
    "two-numbers": b"[0 0]",
    "five-numbers": b"[0 0 9 9 9]",
    "null-item": b"[0 0 null 9]",
    "booleans": b"[0 0 true true]",
    "not-finite": b"[0 0 9 " + b"9" * 400 + b".5]",
    "integer": b"5",
    "stream": b"4 0 R",
}


@pytest.mark.parametrize("value", CONTENTS.values(), ids=CONTENTS)
def test_contents_must_be_streams(tmp_path, value):
    with pytest.raises(CaptureError, match="invalid /Contents"):
        inventory(tmp_path, raw_pdf(b"/Contents " + value))


@pytest.mark.parametrize("value", BOX.values(), ids=BOX)
@pytest.mark.parametrize("key", BOXES)
def test_a_page_box_must_be_four_finite_numbers(tmp_path, key, value):
    entry = b"/%s %s" % (key.encode(), value)
    with pytest.raises(CaptureError, match="invalid MediaBox or CropBox"):
        inventory(tmp_path, raw_pdf(entry))
    with pytest.raises(CaptureError, match="invalid MediaBox or CropBox"):
        inventory(tmp_path, raw_pdf(tree=entry))


@pytest.mark.parametrize("value", [b"0", b"-1", b"true", b"/A", b"[1]", b"(1)", b"9" * 400 + b".5"])
def test_user_unit_must_be_a_positive_number(tmp_path, value):
    with pytest.raises(CaptureError, match="invalid /UserUnit"):
        inventory(tmp_path, raw_pdf(b"/UserUnit " + value))


@pytest.mark.parametrize("value", [b"4 0 R", b"[0 0 true true]"])
def test_a_page_image_refuses_the_same_boxes(value):
    from iceshelf_capture.native_raster import resolve_boxes

    with pytest.raises(CaptureError, match="invalid MediaBox or CropBox"):
        resolve_boxes(raw_pdf(b"/CropBox " + value), (1,))


@pytest.mark.parametrize("parent", [b"5", b"/A", b"(x)", b"[2 0 R]", b"true"])
def test_a_page_tree_parent_must_be_a_dictionary(tmp_path, parent):
    with pytest.raises(CaptureError, match="page tree is invalid"):
        inventory(tmp_path, raw_pdf(b"/MediaBox [0 0 9 9]", parent=parent))


@pytest.mark.parametrize(
    "catalog",
    [
        b"/Names 4 0 R",
        b"/Dests 4 0 R",
        b"/Dests << /A#ff [3 0 R /Fit] >>",
        b"/Outlines << /First << /Title (t) /Dest [3 0 R /A#ff] >> >>",
        b"/Outlines << /First << /Title (t) /Dest /A#ff >> >>",
    ],
    ids=["names-stream", "dests-stream", "dests-key", "view-name", "destination-name"],
)
def test_an_odd_catalog_does_not_end_the_worker(tmp_path, catalog):
    result = inventory(tmp_path, raw_pdf(catalog=catalog))
    assert result.inventory.source.page_count == 1


def test_a_well_formed_page_keeps_its_values(tmp_path):
    """Absent and null entries keep their defaults, and inherited values their effect."""
    for page in (b"", b"/Contents null", b"/Contents []", b"/CropBox null /UserUnit null"):
        geometry = inventory(tmp_path, raw_pdf(page)).geometry[0]
        assert geometry.media_box == geometry.crop_box == geometry.art_box == (0, 0, 200, 300)
        assert geometry.user_unit == 1
    page = b"/Contents [4 0 R 4 0 R] /UserUnit 1.5"
    result = inventory(tmp_path, raw_pdf(page, tree=b"/CropBox [10 20 30.5 40] /Rotate 90"))
    assert result.geometry[0].crop_box == result.geometry[0].trim_box == (10, 20, 30.5, 40)
    assert result.geometry[0].user_unit == 1.5
    assert result.inventory.pages[0].rotation_clockwise == 90


@pytest.mark.parametrize(
    "page",
    [
        b"/Contents [4 0 R null]",
        b"/Contents 5",
        b"/CropBox [/A /A /A /A]",
        b"/CropBox [0 0]",
        b"/UserUnit /A",
    ],
)
def test_the_isolated_worker_reports_a_rejected_input(tmp_path, page):
    path = tmp_path / "input.pdf"
    path.write_bytes(raw_pdf(page))
    with pytest.raises((CaptureError, IsolationError)) as caught:
        inspect_pdf(path)
    assert caught.value.code == "INPUT_REJECTED"


def test_a_malformed_file_does_not_stop_the_promotion_round(tmp_path):
    staging, spool, state = (tmp_path / name for name in ("staging", "spool", "state"))
    for directory in (staging, spool, state):
        directory.mkdir()
    with Promoter(staging, spool, state, quiet=0) as promoter:
        # The promoter must observe the close of each file, so write after it started.
        (staging / "a-bad.pdf").write_bytes(raw_pdf(b"/Contents [4 0 R null]"))
        (staging / "b-good.pdf").write_bytes(raw_pdf())
        report = promoter.round()
    assert [(q.staging_name, q.reason, q.error_code) for q in report.quarantined] == [
        ("a-bad.pdf", "inspect_failed", None)
    ]
    assert [p.staging_name for p in report.promoted] == ["b-good.pdf"]
