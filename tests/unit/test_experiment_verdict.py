"""The arithmetic of the report, against numbers from a paper and numbers worked out by hand."""

import pytest

from control.experiments import difference, requests_missing, requests_needed, verdict, wilson


@pytest.mark.parametrize(
    ("part", "whole", "low", "high"),
    [
        (10, 100, 0.0552, 0.1744),
        (0, 10, 0, 0.2775),  # not "exactly 0%", as the simple formula would say
        (10, 10, 0.7225, 1),
        (81, 263, 0.2553, 0.3662),  # Newcombe 1998, table I
        (0, 0, 0, 1),
    ],
)
def test_the_interval_of_one_share(part, whole, low, high):
    assert wilson(part, whole) == pytest.approx((low, high), abs=1e-4)


def test_the_interval_of_a_difference():
    # Newcombe 1998, example (a), method 10: 56/70 against 48/80.
    d = difference((48, 80), (56, 70))
    assert (d["found"], d["low"], d["high"]) == pytest.approx((0.2, 0.0524, 0.3339), abs=1e-4)
    back = difference((56, 70), (48, 80))
    assert (back["low"], back["high"]) == pytest.approx((-d["high"], -d["low"]))
    assert difference((0, 0), (1, 2)) is None and difference((1, 2), (0, 0)) is None


def test_how_many_requests_a_test_needs():
    # 2.8² * (0.05 * 0.95 / 0.5 + 0.10 * 0.90 / 0.5) / 0.05² = 7.84 * 0.275 / 0.0025 = 862.4
    assert requests_needed(0.05, 0.05, 0.5) == 863
    # 7.84 * (0.0475 / 0.9 + 0.09 / 0.1) / 0.0025 = 2987.9: a small B needs more in all
    assert requests_needed(0.05, 0.05, 0.1) == 2988
    # Nothing failed so far, and then nearly everything: neither may break the formula.
    assert requests_needed(0, 0.05, 0.5) == 298
    assert requests_needed(1, 0.05, 0.5) == 298


def test_how_many_are_missing():
    test = {"needed": 1000, "share": 0.1}  # 900 for A and 100 for B
    assert requests_missing(test, 0, 0) == 1000
    assert requests_missing(test, 450, 40) == 600, "B has 40%, so 60% of the plan is left"
    assert requests_missing(test, 450, 100) == 500
    assert requests_missing(test, 900, 100) == 0
    assert requests_missing(test, 5000, 99) == 10, "more of A does not replace the last one of B"


# Of 1,000 requests each. Wilson: 5% is 3.8 to 6.5, 6% is 4.7 to 7.6, 10% is 8.3 to 12.0.
FIVE, SIX, TEN = (50, 1000), (60, 1000), (100, 1000)
NO_VOTES = (0, 0)


@pytest.mark.parametrize(
    ("missing", "failed_a", "failed_b", "up_a", "up_b", "sentence"),
    [
        (0, FIVE, TEN, NO_VOTES, NO_VOTES, "B is worse: it fails more often."),
        (0, TEN, FIVE, NO_VOTES, NO_VOTES, "B is better: it fails less often."),
        (0, FIVE, SIX, NO_VOTES, NO_VOTES, "No clear difference."),
        (0, FIVE, SIX, (80, 100), (50, 100), "B is worse: it gets fewer thumbs up."),
        (0, FIVE, SIX, (50, 100), (80, 100), "B is better: it gets more thumbs up."),
        (0, FIVE, SIX, (3, 5), (4, 5), "No clear difference."),
        # One clear drawback is enough to say no, whatever else is good.
        (0, TEN, FIVE, (80, 100), (50, 100), "B is worse: it gets fewer thumbs up."),
        (0, FIVE, TEN, (50, 100), (80, 100), "B is worse: it fails more often."),
        # However clear it looks: before the planned number there is no verdict.
        (1200, FIVE, TEN, NO_VOTES, NO_VOTES, "Too early: about 1,200 more requests are needed."),
        (0, (0, 0), (0, 0), NO_VOTES, NO_VOTES, "No clear difference."),
    ],
)
def test_the_verdict(missing, failed_a, failed_b, up_a, up_b, sentence):
    found = verdict(missing, difference(failed_a, failed_b), difference(up_a, up_b))
    assert found[1] == sentence
