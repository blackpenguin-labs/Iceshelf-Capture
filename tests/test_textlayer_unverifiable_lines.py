"""Planning skips a page whose text layer Apply could never verify (#73).

The whole page is skipped, because a page with a missing line would look complete. The check
is the one that verifies the finished derivative, so the two cannot drift apart.
"""

import io
import json
from dataclasses import replace

import pikepdf
import pytest

from corpus.scansim import Distortion, simulate
from corpus.testpack import build
from iceshelf_capture import textlayer_planning
from iceshelf_capture.batch_compose import create_batch_plan
from iceshelf_capture.batch_execution import apply_batch_plan
from iceshelf_capture.limits import DEFAULT_LIMITS
from iceshelf_capture.models_batch import Layout, LayoutOutput
from iceshelf_capture.models_recognition import OCRRules, RecognitionProfile
from iceshelf_capture.ocr_limits import MAX_LINES, MAX_PAGE_TEXT
from iceshelf_capture.recognition import recognize_pdf
from iceshelf_capture.status import run_status
from iceshelf_capture.textlayer_execution import apply_textlayer_plan
from iceshelf_capture.textlayer_planning import create_textlayer_plan

pytestmark = pytest.mark.tessdata

PROFILE = RecognitionProfile(
    name="unverifiable", revision=1, dpi=200, ocr=OCRRules(languages=("deu",))
)
KEPT = {
    "umlauts": "\u00e4\u00f6\u00fc\u00c4\u00d6\u00dc\u00df\u1e9e",
    "soft_hyphen": "Rech\u00adnung",
    "nbsp": "10\u00a0Euro",
    "combining": "Mu\u0308ller",
    "dashes": "a\u2013b\u2014c\u2011d",
    "euro": "12,50 \u20ac",
    "tab": "Summe\t12",
    "line_feed": "Summe\n12",
}
SKIPPED = {
    "ligature_fi": "\ufb01nanz",
    "non_bmp": "\U0001d504bc",
    "whitespace_only": "   ",
    "nul": "a\x00b",
}


def _prepare(root, name, reserved_font):
    pack, _ = build()
    with pikepdf.open(io.BytesIO(pack)) as pdf:
        for index in reversed(range(len(pdf.pages))):
            if index not in (4, 5):
                del pdf.pages[index]
        data = io.BytesIO()
        pdf.save(data)
    source = root / f"{name}.pdf"
    source.write_bytes(simulate(data.getvalue(), [Distortion(), Distortion()]))
    if reserved_font:
        with pikepdf.open(source, allow_overwriting_input=True) as pdf:
            resources = pdf.pages[0].obj.get("/Resources", pikepdf.Dictionary())
            fonts = resources.get("/Font", pikepdf.Dictionary())
            fonts["/SPCAPText"] = pdf.make_indirect(
                pikepdf.Dictionary(
                    Type=pikepdf.Name.Font,
                    Subtype=pikepdf.Name.Type1,
                    BaseFont=pikepdf.Name.Helvetica,
                )
            )
            resources["/Font"] = fonts
            pdf.pages[0].obj["/Resources"] = resources
            pdf.save(source)
    observed = json.loads(recognize_pdf(source, PROFILE).model_dump_json())
    layout = Layout(schema_version="layout/1", outputs=(LayoutOutput(pages=("1:1", "1:2")),))
    run = root / f"{name}-run"
    apply_batch_plan(create_batch_plan([source], layout), [source], run)
    return run, observed


@pytest.fixture(scope="module")
def ordinary(tmp_path_factory):
    return _prepare(tmp_path_factory.mktemp("ordinary"), "ordinary", reserved_font=False)


@pytest.fixture(scope="module")
def reserved(tmp_path_factory):
    return _prepare(tmp_path_factory.mktemp("reserved"), "reserved", reserved_font=True)


def _plan(tmp_path, prepared, line=None, limits=DEFAULT_LIMITS):
    """``line`` replaces the first line of the first page, a list all lines of that page."""
    run, observed = prepared
    observed = json.loads(json.dumps(observed))
    items = observed["observations"]
    first = next(item for item in items if item["kind"] == "ocr_text")
    if isinstance(line, list):
        page = first["source_page_id"]
        others = [i for i in items if i["kind"] != "ocr_text" or i["source_page_id"] != page]
        observed["observations"] = [*others, *({**first, "value": value} for value in line)]
    elif line is not None:
        first["value"] = line
    path = tmp_path / "observations.json"
    path.write_text(json.dumps(observed))
    plan = create_textlayer_plan(run, [path], profiles=(PROFILE,), _remaining=lambda: limits)
    return plan, run, path


def _apply(tmp_path, planned):
    plan, run, path = planned
    apply_textlayer_plan(plan, run, [path], tmp_path / "searchable")
    return run_status(tmp_path / "searchable").state


@pytest.mark.parametrize("line", KEPT.values(), ids=KEPT)
def test_ordinary_text_is_added(tmp_path, ordinary, line):
    planned = _plan(tmp_path, ordinary, line)
    page = planned[0].outputs[0].pages[0]
    assert (page.decision, page.reason) == ("add", "ocr")
    assert _apply(tmp_path, planned) == "complete"


@pytest.mark.parametrize("line", SKIPPED.values(), ids=SKIPPED)
def test_text_that_apply_cannot_verify_skips_only_its_page(tmp_path, ordinary, line):
    planned = _plan(tmp_path, ordinary, line)
    first, second = planned[0].outputs[0].pages
    assert (first.decision, first.reason) == ("skip", "unverifiable_text")
    assert (first.lines, first.line_count, first.stream_sha256) == ((), 0, None)
    assert first.ocr_confidence is not None
    assert (second.decision, second.reason) == ("add", "ocr")
    assert _apply(tmp_path, planned) == "complete"


def test_a_page_with_the_reserved_font_name_is_skipped(tmp_path, reserved):
    planned = _plan(tmp_path, reserved)
    first, second = planned[0].outputs[0].pages
    assert (first.decision, first.reason) == ("skip", "reserved_font_resource")
    assert (second.decision, second.reason) == ("add", "ocr")
    assert _apply(tmp_path, planned) == "complete"


def test_a_page_with_more_characters_than_one_font_holds_skips_only_itself(tmp_path, ordinary):
    ranges = (range(0x20, 0xD800), range(0xE000, 0x10000 + 2079))
    text = "".join(chr(code) for codes in ranges for code in codes)
    assert len(text) == 65535
    lines = [text[start : start + 4096] for start in range(0, len(text), 4096)]
    planned = _plan(tmp_path, ordinary, lines)
    first, second = planned[0].outputs[0].pages
    assert (first.decision, first.reason) == ("skip", "unverifiable_text")
    assert (second.decision, second.reason) == ("add", "ocr")
    assert _apply(tmp_path, planned) == "complete"


@pytest.fixture
def requests(monkeypatch):
    """The page numbers of every text check that planning sends to a worker."""
    sent, run_worker = [], textlayer_planning.run_worker

    def recorded(request, **options):
        if request.operation == "textlayer_text":
            sent.append([page.page_number for page in request.layer_output.pages])
        return run_worker(request, **options)

    monkeypatch.setattr(textlayer_planning, "run_worker", recorded)
    return sent


def test_pages_that_exceed_one_request_together_are_checked_in_several(
    tmp_path, ordinary, requests
):
    line = "a\x00" * 2048  # Six bytes for each NUL in the request.
    planned = _plan(tmp_path, ordinary, [line] * 3)
    assert requests == [[1, 2]]
    # Each page fits into this request, both together do not.
    limits = replace(DEFAULT_LIMITS, request_bytes=46_500)
    assert _plan(tmp_path, ordinary, [line] * 3, limits)[0] == planned[0]
    assert requests[1:] == [[1], [2]]


def test_a_page_that_no_request_can_carry_is_skipped(tmp_path, ordinary, requests):
    limits = replace(DEFAULT_LIMITS, request_bytes=24 * 1024)
    planned = _plan(tmp_path, ordinary, ["Rechnung " * 400] * 10, limits)
    first, second = planned[0].outputs[0].pages
    assert (first.decision, first.reason) == ("skip", "unverifiable_text")
    assert (second.decision, second.reason) == ("add", "ocr")
    assert requests == [[2]]


def test_one_worker_checks_a_bounded_amount_of_text(tmp_path, ordinary, requests, monkeypatch):
    planned = _plan(tmp_path, ordinary)
    pages = [len(page.model_dump_json()) for page in planned[0].outputs[0].pages]
    monkeypatch.setattr(textlayer_planning, "CHECK_BYTES", max(pages))
    assert _plan(tmp_path, ordinary)[0] == planned[0]
    assert requests == [[1, 2], [1], [2]]


def test_a_page_with_more_text_than_one_worker_may_check_is_skipped(tmp_path, ordinary, requests):
    """Recognition never writes that much: it stops at 65,536 characters for a page."""
    planned = _plan(tmp_path, ordinary, ["Rechnung" * 512] * 65)
    first, second = planned[0].outputs[0].pages
    assert (first.decision, first.reason) == ("skip", "unverifiable_text")
    assert (second.decision, second.reason) == ("add", "ocr")
    assert requests == [[2]]


def test_the_most_text_that_recognition_writes_for_a_page_is_checked(tmp_path, ordinary, requests):
    _plan(tmp_path, ordinary, ["\u20ac" * (MAX_PAGE_TEXT // MAX_LINES)] * MAX_LINES)
    assert sorted(sum(requests, [])) == [1, 2]
