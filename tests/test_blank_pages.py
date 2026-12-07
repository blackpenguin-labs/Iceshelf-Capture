"""Blank-page evidence and rule (#145): the image, the PDF, and recognition must all agree."""

import json
import math
from pathlib import Path

import pikepdf
import pytest
from PIL import Image, ImageDraw
from pydantic import ValidationError
from typer.testing import CliRunner

from corpus.testpack import SEPARATOR_VALUE
from iceshelf_capture.batch_compose import create_batch_plan
from iceshelf_capture.blank_pages import is_blank, measure_ink
from iceshelf_capture.cli import app
from iceshelf_capture.errors import CaptureError
from iceshelf_capture.models_blank import BlankPolicy, InkSet, PageInk
from iceshelf_capture.models_observation import Engine, Observation, ProfileRef
from iceshelf_capture.models_proposal import Proposal, ProposalV2
from iceshelf_capture.native_ink import largest_extent, measure_image
from iceshelf_capture.proposals import propose
from iceshelf_capture.publication import sha256
from iceshelf_capture.worker_protocol import WorkerRequest
from tests.test_boundary_models import boundary_set, policy
from tests.test_proposals import observations, pdf, profile  # noqa: F401

ROOT = Path(__file__).resolve().parent.parent
RULE = BlankPolicy(min_background=200, max_ink_share=0.0006, max_extent_px=8)
ENGINE = Engine(name="pdfium", version="1")


def page_pdf(tmp_path, *streams, annotate=()):
    """One page per content stream; ``None`` is an empty page."""
    path = tmp_path / "input.pdf"
    with pikepdf.Pdf.new() as document:
        font = document.make_indirect(
            pikepdf.Dictionary(
                Type=pikepdf.Name.Font,
                Subtype=pikepdf.Name.Type1,
                BaseFont=pikepdf.Name.Helvetica,
            )
        )
        for number, stream in enumerate(streams, 1):
            document.add_blank_page(page_size=(612, 792))
            page = document.pages[-1]
            if stream is not None:
                page.Contents = document.make_stream(stream.encode())
                page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))
            if number in annotate:
                page.Annots = document.make_indirect(
                    pikepdf.Array(
                        [
                            pikepdf.Dictionary(
                                Type=pikepdf.Name.Annot,
                                Subtype=pikepdf.Name.Text,
                                Rect=[10, 10, 20, 20],
                            )
                        ]
                    )
                )
        document.save(path)
    return path


def evidence(path, blanks):
    digest = sha256(path.read_bytes())
    with pikepdf.open(path) as document:
        count = len(document.pages)
    return InkSet(
        source_sha256=digest,
        engine=ENGINE,
        pages=tuple(
            PageInk(
                source_page_id=f"sha256:{digest}:page:{n}",
                background=251,
                ink_share=0.0 if n in blanks else 0.04,
                largest_extent_px=0 if n in blanks else None,
                text_chars=0,
                annotations=0,
            )
            for n in range(1, count + 1)
        ),
    )


def run(path, profile, blanks, *, decisions=None, codes=None):  # noqa: F811
    with pikepdf.open(path) as document:
        count = len(document.pages)
    return propose(
        [path],
        [observations(path, profile, codes or [()] * count)],
        profile,
        boundary_policy=policy() if decisions else None,
        boundary_sets=[boundary_set(path, decisions, confidence=0.93)] if decisions else [],
        blank_policy=RULE,
        ink_sets=[evidence(path, blanks)],
    )


def groups(proposal):
    return [list(output.pages) for output in proposal.layout.outputs]


def test_components_are_eight_connected_and_do_not_wrap_around_a_row():
    assert largest_extent(set(), 10) == 0
    assert largest_extent({11, 22, 33}, 10) == 3  # a diagonal is one component
    assert largest_extent({9, 10}, 10) == 1  # end of one row and start of the next


@pytest.mark.parametrize(
    ("stream", "annotate", "blank"),
    [
        (None, (), True),
        ("0 g 300 400 1.5 1.5 re f", (), True),  # a speck
        ("0.93 G 0.4 w 0 396 m 612 396 l S", (), True),  # a faint fold: under the ink delta
        ("0 g 300 400 8 1.5 re f", (), False),  # a short stroke, about 2.8 mm
        ("0.6 g 300 400 40 6 re f", (), False),  # faint but real
        ("0 g 0 0 612 792 re f", (), False),  # black page: no contrast, but not paper
        ("0.3 g 0 0 612 792 re f", (), False),  # dark uniform cover
        ("BT /F1 12 Tf 3 Tr 100 100 Td (hidden) Tj ET", (), False),  # invisible text layer
        (None, (1,), False),  # an annotation on an empty-looking page
    ],
)
def test_the_worker_measures_what_the_rule_needs(tmp_path, stream, annotate, blank):
    ink = measure_ink(page_pdf(tmp_path, stream, annotate=annotate), isolation="strict")
    assert is_blank(RULE, ink.pages[0]) is blank


def test_dark_and_busy_pages_report_their_evidence(tmp_path):
    path = page_pdf(tmp_path, None, "0 g 0 0 612 792 re f", "0 g 50 50 500 500 re f")
    empty, black, busy = measure_ink(path, isolation="strict").pages
    assert (empty.background, empty.ink_share, empty.largest_extent_px) == (255, 0, 0)
    assert black.background == 0 and black.ink_share == 0
    assert busy.largest_extent_px is None and busy.ink_share > 0.01


@pytest.mark.parametrize(
    ("kind", "value", "symbology", "blank"),
    [
        ("ocr_text", "Rechnung", None, False),
        ("ocr_text", "1", None, False),
        ("ocr_text", " . ", None, True),  # no letter or digit: OCR noise on a speck
        ("zone_text", "A", None, False),
        ("code", "PAYLOAD", "QRCode", False),
        ("code", None, "QRCode", False),  # an unreadable code is still something on the page
    ],
)
def test_anything_recognized_keeps_the_page(kind, value, symbology, blank):
    record = PageInk(
        source_page_id="sha256:" + "a" * 64 + ":page:1",
        background=251,
        ink_share=0,
        largest_extent_px=0,
        text_chars=0,
        annotations=0,
    )
    item = Observation(
        kind=kind,
        source_page_id=record.source_page_id,
        source_sha256="a" * 64,
        profile=ProfileRef(name="p", revision=1),
        engine=ENGINE,
        value=value,
        symbology=symbology,
        review=("unreadable",) if kind == "code" and value is None else (),
    )
    assert is_blank(RULE, record, (item,)) is blank


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("background", 199),
        ("ink_share", 0.00061),
        ("largest_extent_px", 9),
        ("largest_extent_px", None),
        ("text_chars", 1),
        ("annotations", 1),
    ],
)
def test_each_limit_alone_keeps_the_page(field, value):
    base = {
        "source_page_id": "p",
        "background": 200,
        "ink_share": 0.0002,
        "largest_extent_px": 5,
        "text_chars": 0,
        "annotations": 0,
    }
    assert is_blank(RULE, PageInk(**base))
    assert not is_blank(RULE, PageInk(**(base | {field: value})))


def test_a_blank_page_does_not_end_the_document(tmp_path, profile):  # noqa: F811
    result = run(pdf(tmp_path, 3), profile, {2})
    assert isinstance(result, Proposal) and result.status == "ready"
    assert groups(result) == [["1:1", "1:3"]]
    (exclusion,) = result.layout.exclusions
    assert exclusion.page == "1:2" and exclusion.reason.startswith("Blank page; ink share 0.000000")
    assert "policy sha256:" in exclusion.reason and "evidence sha256:" in exclusion.reason
    assert [a.operation for a in result.actions] == ["split", "exclude"]
    assert result.actions[1].source_page_id == "input-1:page:2"


def test_a_model_start_after_a_blank_page_still_splits(tmp_path, profile):  # noqa: F811
    path = pdf(tmp_path, 4)
    decisions = ["continues", "continues", "starts_document", "continues"]
    result = run(path, profile, {2}, decisions=decisions)
    assert isinstance(result, ProposalV2) and result.status == "ready"
    assert groups(result) == [["1:1"], ["1:3", "1:4"]]


@pytest.mark.parametrize("decision", ["starts_document", "continues", "undecided", None])
def test_the_decision_on_a_blank_page_does_not_count(tmp_path, profile, decision):  # noqa: F811
    path = pdf(tmp_path, 3)
    result = propose(
        [path],
        [observations(path, profile, [(), (), ()])],
        profile,
        boundary_policy=policy(release="automatic"),
        boundary_sets=[boundary_set(path, ["continues", decision, "continues"], confidence=0.93)],
        blank_policy=RULE,
        ink_sets=[evidence(path, {2})],
    )
    if decision is None:  # coverage stays an evidence defect, whatever the page holds
        assert [r.reason for r in result.review] == ["missing_boundary_observations"]
    else:
        assert result.status == "ready" and groups(result) == [["1:1", "1:3"]]


def test_leading_and_trailing_blank_pages(tmp_path, profile):  # noqa: F811
    result = run(pdf(tmp_path, 4), profile, {1, 4})
    assert groups(result) == [["1:2", "1:3"]]
    start = next(a for a in result.actions if a.operation == "split")
    assert start.source_page_id == "input-1:page:2" and start.reason.startswith("Input boundary")
    assert [e.page for e in result.layout.exclusions] == ["1:1", "1:4"]


def test_a_leading_blank_page_makes_the_next_page_the_input_start(tmp_path, profile):  # noqa: F811
    path = pdf(tmp_path, 3)
    result = propose(
        [path],
        [observations(path, profile, [(), (), ()])],
        profile,
        boundary_policy=policy(release="automatic"),
        # A model's "continues" or start on the first retained page has nothing to continue.
        boundary_sets=[
            boundary_set(path, ["continues", "starts_document", "continues"], confidence=0.93)
        ],
        blank_policy=RULE,
        ink_sets=[evidence(path, {1})],
    )
    assert result.status == "ready" and groups(result) == [["1:2", "1:3"]]


def test_an_all_blank_input_goes_to_review(tmp_path, profile):  # noqa: F811
    result = run(pdf(tmp_path, 2), profile, {1, 2})
    assert result.status == "review_required" and result.layout is None
    assert [r.reason for r in result.review] == ["no_document_pages"]


def test_a_separator_stays_a_separator_across_a_blank_page(tmp_path, profile):  # noqa: F811
    codes = [(), (SEPARATOR_VALUE,), (), ()]
    result = run(pdf(tmp_path, 4), profile, {3}, codes=codes)
    assert groups(result) == [["1:1"], ["1:4"]]
    assert [e.page for e in result.layout.exclusions] == ["1:2", "1:3"]


def test_a_page_with_a_code_is_not_blank_whatever_the_evidence(tmp_path, profile):  # noqa: F811
    result = run(pdf(tmp_path, 3), profile, {2}, codes=[(), ("SOMETHING",), ()])
    assert groups(result) == [["1:1", "1:2", "1:3"]] and not result.layout.exclusions


@pytest.mark.parametrize("mismatch", ["source", "pages", "order"])
def test_foreign_evidence_is_rejected(tmp_path, profile, mismatch):  # noqa: F811
    path = pdf(tmp_path, 2)
    ink = evidence(path, set())
    if mismatch == "source":
        ink = ink.model_copy(update={"source_sha256": "0" * 64})
    elif mismatch == "pages":
        ink = ink.model_copy(update={"pages": ink.pages[:1]})
    else:
        ink = ink.model_copy(update={"pages": ink.pages[::-1]})
    with pytest.raises(CaptureError, match="Ink evidence source or page mismatch"):
        propose(
            [path],
            [observations(path, profile, [(), ()])],
            profile,
            blank_policy=RULE,
            ink_sets=[ink],
        )


def test_policy_and_evidence_go_together(tmp_path, profile):  # noqa: F811
    path = pdf(tmp_path, 2)
    obs = [observations(path, profile, [(), ()])]
    with pytest.raises(CaptureError, match="requires a blank policy"):
        propose([path], obs, profile, ink_sets=[evidence(path, set())])
    with pytest.raises(CaptureError, match="one ink set"):
        propose([path], obs, profile, blank_policy=RULE)


def test_without_the_options_nothing_changes(tmp_path, profile):  # noqa: F811
    path = pdf(tmp_path, 3)
    obs = [observations(path, profile, [(), (), ()])]
    plain = propose([path], obs, profile)
    kept = propose([path], obs, profile, blank_policy=RULE, ink_sets=[evidence(path, set())])
    assert plain.model_dump_json() == kept.model_dump_json()
    assert groups(plain) == [["1:1", "1:2", "1:3"]]


def test_the_layout_composes_and_accounts_for_the_blank_page(tmp_path, profile):  # noqa: F811
    path = pdf(tmp_path, 3)
    result = run(path, profile, {2})
    plan = create_batch_plan([path], result.layout)
    assert [e.reason for e in plan.exclusions] == [result.layout.exclusions[0].reason]
    assert len(plan.outputs) == 1 and len(plan.outputs[0].pages) == 2


def test_cli_measures_then_proposes_and_never_overwrites(tmp_path, profile):  # noqa: F811
    source = page_pdf(tmp_path, "0 g 50 50 500 500 re f", None, "0 g 50 50 500 500 re f")
    ink, proposal, layout = (tmp_path / name for name in ("ink.json", "p.json", "l.json"))
    runner = CliRunner()
    done = runner.invoke(app, ["ink", str(source), "--output", str(ink)])
    assert done.exit_code == 0 and json.loads(done.stdout)["pages"] == 3
    assert runner.invoke(app, ["ink", str(source), "--output", str(ink)]).exit_code != 0
    rules = tmp_path / "policy.json"
    rules.write_text(RULE.model_dump_json())
    stored = tmp_path / "profile.json"
    stored.write_text(profile.model_dump_json())
    observed = tmp_path / "obs.json"
    observed.write_text(observations(source, profile, [(), (), ()]).model_dump_json())
    done = runner.invoke(
        app,
        [
            "propose", str(source),
            "--observations", str(observed),
            "--profile", str(stored),
            "--output", str(proposal),
            "--layout", str(layout),
            "--blank-policy", str(rules),
            "--ink", str(ink),
        ],
    )  # fmt: skip
    assert done.exit_code == 0, done.stdout
    written = json.loads(layout.read_text())
    assert [o["pages"] for o in written["outputs"]] == [["1:1", "1:3"]]
    assert written["exclusions"][0]["page"] == "1:2"


def test_cli_rejects_a_malformed_policy(tmp_path, profile):  # noqa: F811
    with pytest.raises(ValidationError):
        BlankPolicy(min_background=10, max_ink_share=0.0002, max_extent_px=5)
    with pytest.raises(ValidationError):
        BlankPolicy(min_background=200, max_ink_share=0.5, max_extent_px=5)


@pytest.mark.parametrize(
    "options",
    [{}, {"pages": (2, 1)}, {"pages": (1, 1)}],
)
def test_worker_request_requires_ascending_pages(options):
    with pytest.raises(ValidationError):
        WorkerRequest(operation="page_ink", input_path="x.pdf", **options)


def pen_on_paper(points, width_mm, level):
    """A stroke drawn at 600 dpi and box-sampled down to a 100 dpi A4 page, as a scan would be."""
    scale = 6
    page = Image.new("L", (827 * scale, 1169 * scale), 245)
    width = max(1, round(width_mm / 25.4 * 100 * scale))
    ImageDraw.Draw(page).line(points, fill=level, width=width)
    return page.resize((827, 1169), Image.BOX)


@pytest.mark.parametrize(
    ("points", "width_mm", "level"),
    [
        ([(1500 + i * 12, 3000 + int(120 * math.sin(i / 14))) for i in range(180)], 0.15, 190),
        ([(2000, 1000), (2000, 6000)], 0.1, 20),
        ([(600, 3000), (4000, 3000)], 0.1, 20),
    ],
    ids=["faint-curve", "vertical-hairline", "horizontal-hairline"],
)
def test_thin_pen_strokes_survive_the_noise_filter(points, width_mm, level):
    _, share, extent = measure_image(pen_on_paper(points, width_mm, level))
    assert share > 0 and extent > RULE.max_extent_px


def test_a_stroke_too_thin_and_too_pale_is_a_known_limit():
    """A documented limit: 0.1 mm at about a quarter of the paper's contrast."""
    _, share, extent = measure_image(pen_on_paper([(2000, 1000), (2000, 6000)], 0.1, 190))
    assert (share, extent) == (0.0, 0)
