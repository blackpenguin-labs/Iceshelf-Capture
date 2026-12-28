"""The gate of the skew evaluation: a believed wrong angle fails it, an honest gap does not."""

from types import SimpleNamespace

import pytest

from corpus.eval_skew import FULL_LINES, judged, summarize


@pytest.mark.parametrize(
    ("expected", "angle", "review", "result"),
    [
        (4, 4.2, (), "right"),
        (4, 3.6, (), "imprecise"),
        (4, 2.0, (), "wrong"),
        (4, 0.0, (), "hidden"),
        # ``propose`` turns a page from 0.3 degrees on, so a level page must stay below.
        (0, 0.3, (), "wrong"),
        (0, -0.4, (), "wrong"),
        (0, 0.299, (), "wrong"),  # Rounded to 0.30 first.
        (0, -0.299, (), "wrong"),
        (0, 0.29, (), "right"),
        (0, -0.1, (), "right"),
        (4, None, ("Skew not measured reliably",), "not_measured"),
        # An angle beyond the maximum blocks the proposal, and it is still a measured angle.
        (10, 15.0, ("Skew exceeds maximum degrees",), "wrong"),
    ],
)
def test_every_angle_is_judged(expected, angle, review, result):
    assert judged(expected, SimpleNamespace(skew_degrees=angle, review=review)) == result


def row(result, kind="receipt"):
    return {"kind": kind, "scan": "noisy", "result": result}


def test_the_gate_accepts_gaps_only_on_sparse_pages():
    assert summarize([row("right"), row("not_measured"), row("imprecise")])["ok"]
    assert not summarize([row("wrong")])["ok"]
    assert not summarize([row("hidden")])["ok"]
    assert not summarize([row("not_measured", FULL_LINES[0])])["ok"]
    assert not summarize([])["ok"]
