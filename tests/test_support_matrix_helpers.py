"""The support matrix checks hold on plain pages and fail on the defects they exist for (#19)."""

import io
import math
import os

import pikepdf
import pytest

from iceshelf_capture.errors import CaptureError
from tests.deskew_fixtures import image_page
from tests.feature_helpers import make_feature_pdf
from tests.support_matrix_helpers import (
    OPERATIONS,
    PAGE,
    Occurrence,
    assert_outputs,
    assert_pages,
    assert_rejected,
    identity_pdf,
    page_facts,
    prepare,
    removed,
    scan_pdf,
)


def plain_sources(name, tmp_path):
    if name == "deskew":
        return [scan_pdf(tmp_path / "scan.pdf")]
    first = identity_pdf(tmp_path / "first.pdf")
    if name == "merge":
        return [first, identity_pdf(tmp_path / "second.pdf", 2, label="OTHER")]
    return [first]


@pytest.mark.parametrize("name", OPERATIONS)
def test_plain_pages_keep_identity_content_and_geometry(tmp_path, name):
    sources = plain_sources(name, tmp_path)
    before = [source.read_bytes() for source in sources]
    prepared = prepare(name, sources)
    output = tmp_path / "run"
    prepared.apply(output)
    assert_outputs(prepared, sources, output)
    assert removed(output) == set()
    assert [source.read_bytes() for source in sources] == before


@pytest.mark.parametrize("name", [name for name in OPERATIONS if name != "deskew"])
def test_a_plan_built_without_the_planner_applies_to_the_same_pages(tmp_path, name):
    sources = plain_sources(name, tmp_path)
    checked, unchecked = prepare(name, sources), prepare(name, sources, checked=False)
    assert unchecked.plan == checked.plan
    output = tmp_path / "run"
    unchecked.apply(output)
    assert_outputs(unchecked, sources, output)


def _move_first_page_to_the_end(pdf):
    pdf.pages.append(pdf.pages[0])
    del pdf.pages[0]


def _drop_last_page(pdf):
    del pdf.pages[2]


def _blank_last_page(pdf):
    pdf.pages[2].obj.Contents = pdf.make_stream(b"")


def _set(key, value):
    def change(pdf):
        pdf.pages[0].obj[key] = value

    return change


DEFECTS = {
    "pages swapped": _move_first_page_to_the_end,
    "page lost": _drop_last_page,
    "content lost": _blank_last_page,
    "rotation added": _set("/Rotate", 180),
    "crop box added": _set("/CropBox", pikepdf.Array([10, 10, 190, 290])),
    # Invisible in a render: only the box comparison can see it.
    "trim box added": _set("/TrimBox", pikepdf.Array([5, 5, 195, 295])),
    "user unit added": _set("/UserUnit", 2),
}


@pytest.mark.parametrize("defect", DEFECTS)
def test_the_page_check_fails_on_a_defect(tmp_path, defect):
    source = identity_pdf(tmp_path / "source.pdf")
    pages = [Occurrence(0, number) for number in (1, 2, 3)]
    assert_pages(source, pages, [source])
    damaged = tmp_path / "damaged.pdf"
    with pikepdf.open(source) as pdf:
        DEFECTS[defect](pdf)
        pdf.save(damaged)
    with pytest.raises(AssertionError):
        assert_pages(damaged, pages, [source])


def test_the_page_check_tells_the_inputs_of_a_merge_apart(tmp_path):
    first = identity_pdf(tmp_path / "first.pdf")
    second = identity_pdf(tmp_path / "second.pdf", label="OTHER")
    assert_pages(second, [Occurrence(1, number) for number in (1, 2, 3)], [first, second])
    with pytest.raises(AssertionError):
        assert_pages(second, [Occurrence(0, number) for number in (1, 2, 3)], [first, second])


def _invisible_text(label):
    def change(pdf):
        for number, page in enumerate(pdf.pages, start=1):
            page.obj.Contents = pdf.make_stream(
                f"BT 3 Tr /F1 12 Tf 20 270 Td ({label} {number}) Tj ET".encode()
            )

    return change


def test_the_page_check_reads_text_that_no_render_shows(tmp_path):
    source = identity_pdf(tmp_path / "source.pdf", change=_invisible_text("HIDDEN"))
    other = identity_pdf(tmp_path / "other.pdf", change=_invisible_text("CHANGED"))
    pages = [Occurrence(0, number) for number in (1, 2, 3)]
    assert page_facts(source, 0).pixels == page_facts(other, 0).pixels
    assert_pages(source, pages, [source])
    with pytest.raises(AssertionError):
        assert_pages(other, pages, [source])


def test_the_page_check_tells_pages_apart_whose_content_is_cropped_away(tmp_path):
    def crop(pdf):
        for page in pdf.pages:
            page.obj.CropBox = pikepdf.Array([0, 0, 20, 20])

    source = identity_pdf(tmp_path / "source.pdf", change=crop)
    pages = [Occurrence(0, number) for number in (1, 2, 3)]
    assert page_facts(source, 0).pixels == page_facts(source, 1).pixels
    assert_pages(source, pages, [source])
    swapped = tmp_path / "swapped.pdf"
    with pikepdf.open(source) as pdf:
        _move_first_page_to_the_end(pdf)
        pdf.save(swapped)
    with pytest.raises(AssertionError):
        assert_pages(swapped, pages, [source])


def test_scanned_pages_stay_distinct_up_to_nine(tmp_path):
    source = scan_pdf(tmp_path / "scan.pdf", 9)
    assert len({page_facts(source, index).pixels for index in range(9)}) == 9
    with pytest.raises(AssertionError):
        scan_pdf(tmp_path / "many.pdf", 10)


def _hollow(image):
    image.paste(0, (30, 130, 90, 154))
    image.paste(255, (34, 134, 86, 150))


def _deskewed(tmp_path, angle="3.00"):
    source = scan_pdf(tmp_path / "scan.pdf")
    prepared = prepare("deskew", [source], angle=angle)
    prepared.apply(tmp_path / "run")
    return source, prepared, tmp_path / "run" / prepared.files[0]


def _undo_the_turn(pdf):
    pdf.pages[0].obj.Contents[0] = pdf.make_stream(b"q")


def _shift_instead_of_turning(pdf):
    # Moves the block about as far as the turn would move its center, without turning it.
    pdf.pages[0].obj.Contents[0] = pdf.make_stream(b"q 1 0 0 1 0 2.666667 cm")


def _wrap(degrees, scale=(1.0, 1.0), suffix=b"Q"):
    """A change that replaces the wrapper by a turn about the page center after a scaling."""

    def change(pdf):
        radians = math.radians(degrees)
        a, b = math.cos(radians) * scale[0], -math.sin(radians) * scale[0]
        c, d = math.sin(radians) * scale[1], math.cos(radians) * scale[1]
        e, f = 100 - (a * 100 + c * 150), 150 - (b * 100 + d * 150)
        contents = pdf.pages[0].obj.Contents
        contents[0] = pdf.make_stream(
            f"q {a:.6f} {b:.6f} {c:.6f} {d:.6f} {e:.6f} {f:.6f} cm".encode()
        )
        contents[len(contents) - 1] = pdf.make_stream(suffix)

    return change


def _exchange_the_image(pdf):
    with pikepdf.open(io.BytesIO(image_page(_hollow, page=PAGE, dpi=72))) as single:
        data = single.pages[0].obj.Resources.XObject.Scan.read_raw_bytes()
    pdf.pages[0].obj.Resources.XObject.Scan.write(data, filter=pikepdf.Name.DCTDecode)


def _change_the_content(pdf):
    pdf.pages[0].obj.Contents[1] = pdf.make_stream(b"q Q")


DESKEW_DEFECTS = {
    "turn undone": (_undo_the_turn, "not deskewed"),
    "shifted, not turned": (_shift_instead_of_turning, "not deskewed"),
    "half turn on top": (_wrap(183), "is not a turn"),
    "mirrored": (_wrap(3, (-1.0, 1.0)), "is not a turn"),
    "stretched": (_wrap(3, (1.2, 0.833333)), "is not a turn"),
    # White on white: invisible to the render, so only the wrapper check can see it.
    "drawing after the page": (_wrap(3, suffix=b"Q 1 g 0 0 1 1 re f"), "more than a matrix"),
    "image exchanged": (_exchange_the_image, "image content differs"),
    "content changed": (_change_the_content, "content streams are not wrapped"),
}


@pytest.mark.parametrize("defect", DESKEW_DEFECTS)
def test_the_deskew_check_fails_on_a_defect(tmp_path, defect):
    source, prepared, result = _deskewed(tmp_path)
    assert_pages(result, prepared.pages[0], [source])
    same = tmp_path / "same.pdf"
    with pikepdf.open(result) as pdf:
        _wrap(3)(pdf)
        pdf.save(same)
    assert_pages(same, prepared.pages[0], [source])
    change, reason = DESKEW_DEFECTS[defect]
    damaged = tmp_path / "damaged.pdf"
    with pikepdf.open(result) as pdf:
        change(pdf)
        pdf.save(damaged)
    with pytest.raises(AssertionError, match=reason):
        assert_pages(damaged, prepared.pages[0], [source])


def test_the_deskew_check_fails_on_an_untouched_or_another_page(tmp_path):
    source = scan_pdf(tmp_path / "scan.pdf")
    rest = [Occurrence(0, 2), Occurrence(0, 3)]
    for page in (1, 3):
        with pytest.raises(AssertionError, match="content streams are not wrapped"):
            assert_pages(source, [Occurrence(0, page, deskew=3.0), *rest], [source])


def test_the_deskew_check_knows_the_direction(tmp_path):
    source, prepared, result = _deskewed(tmp_path, "-3.00")
    assert_pages(result, prepared.pages[0], [source])
    other_way = [Occurrence(0, 1, deskew=3.0), Occurrence(0, 2), Occurrence(0, 3)]
    with pytest.raises(AssertionError, match="not deskewed by 3.0"):
        assert_pages(result, other_way, [source])
    half = [Occurrence(0, 1, deskew=-1.5), Occurrence(0, 2), Occurrence(0, 3)]
    with pytest.raises(AssertionError, match="not deskewed by -1.5"):
        assert_pages(result, half, [source])


def _refuse(code="UNSUPPORTED_FEATURE"):
    raise CaptureError("synthetic", code=code)


def test_the_rejection_check_accepts_a_real_rejection_at_plan_and_at_apply(tmp_path):
    signed = make_feature_pdf(tmp_path / "signed.pdf", "signatures")
    output = tmp_path / "run"
    assert_rejected(
        lambda: prepare("reorder", [signed]),
        sources=[signed],
        output=output,
        mentions="digital signature",
    )
    unchecked = prepare("reorder", [signed], checked=False)
    assert_rejected(
        lambda: unchecked.apply(output),
        sources=[signed],
        output=output,
        mentions="digital signature",
    )


def test_the_rejection_check_fails_when_nothing_is_rejected(tmp_path):
    source = identity_pdf(tmp_path / "source.pdf")
    with pytest.raises(pytest.fail.Exception):
        assert_rejected(lambda: None, sources=[source], output=tmp_path / "run")


def test_the_rejection_check_fails_on_another_code(tmp_path):
    source = identity_pdf(tmp_path / "source.pdf")
    with pytest.raises(AssertionError, match="PLAN_STALE"):
        assert_rejected(lambda: _refuse("PLAN_STALE"), sources=[source], output=tmp_path / "run")


def test_the_rejection_check_fails_when_an_output_directory_is_left(tmp_path):
    source = identity_pdf(tmp_path / "source.pdf")
    output = tmp_path / "run"

    def call():
        output.mkdir()
        _refuse()

    with pytest.raises(AssertionError, match="left an output entry"):
        assert_rejected(call, sources=[source], output=output)


def test_the_rejection_check_fails_when_a_dangling_link_is_left(tmp_path):
    source = identity_pdf(tmp_path / "source.pdf")
    output = tmp_path / "run"

    def call():
        output.symlink_to(tmp_path / "missing")
        _refuse()

    with pytest.raises(AssertionError, match="left an output entry"):
        assert_rejected(call, sources=[source], output=output)


def test_the_rejection_check_fails_when_an_original_is_touched(tmp_path):
    source = identity_pdf(tmp_path / "source.pdf")

    def call():
        stamp = source.stat().st_mtime_ns + 1_000_000_000
        os.utime(source, ns=(stamp, stamp))
        _refuse()

    with pytest.raises(AssertionError, match="changed an original"):
        assert_rejected(call, sources=[source], output=tmp_path / "run")


def test_the_rejection_check_fails_when_an_original_is_rewritten(tmp_path):
    source = identity_pdf(tmp_path / "source.pdf")

    def call():
        before = source.stat()
        source.write_bytes(source.read_bytes() + b"\n")
        os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
        _refuse()

    with pytest.raises(AssertionError, match="changed an original"):
        assert_rejected(call, sources=[source], output=tmp_path / "run")
