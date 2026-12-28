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
        (0, 0.4, (), "imprecise"),
        (0, 0.1, (), "right"),
        (4, None, ("Skew not measured reliably",), "not_measured"),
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
