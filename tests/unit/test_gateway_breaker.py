"""Pauses, and what is left of the router's memory without Redis. The scripts that run inside Redis
are tested in tests/integration/test_gateway_breaker.py."""

import pytest
from test_gateway_fakes import WORKS, FakeAdapter, fail, make_router, model, redis_away
from test_gateway_router import make_call, outcomes

from common.providers.base import FailureKind
from common.trace import new_trace
from gateway.breaker import MODEL_PAUSE_S, Memory, Seen, pause_after

LIMITED, BROKEN = FailureKind.RATE_LIMITED, FailureKind.RETRYABLE


@pytest.mark.parametrize(
    ("named", "expected"),
    [
        (7.5, 7.5),
        (None, MODEL_PAUSE_S),
        # Nobody means these, and Redis would refuse them.
        (0, MODEL_PAUSE_S),
        (float("inf"), MODEL_PAUSE_S),
        (float("nan"), MODEL_PAUSE_S),
    ],
)
def test_a_429_pauses_for_as_long_as_the_provider_says(named, expected):
    assert pause_after(fail(LIMITED, retry_after_s=named)) == ("rate_limited", expected)


def test_one_5xx_is_no_reason_for_a_pause_but_two_and_a_timeout_are():
    assert pause_after(fail(BROKEN)) is None
    assert pause_after(fail(BROKEN), was_retry=True) == ("retryable", MODEL_PAUSE_S)
    assert pause_after(fail(FailureKind.TIMEOUT)) == ("timeout", MODEL_PAUSE_S)
    assert pause_after(fail(FailureKind.UNAVAILABLE), was_retry=True) is None


async def test_without_redis_nothing_is_known_and_nothing_is_refused():
    memory = Memory(redis_away(), free_tier_limits=True)
    trace = new_trace(team_id=3)
    limited = model("groq/one", rpm_limit=0, rpd_limit=0)
    assert await memory.look(trace, [limited]) == Seen()
    assert await memory.may_test(trace, "groq") is True
    assert await memory.count_request(limited) == 0
    await memory.report(trace, {"cb:groq": "failed"}, limited, ("timeout", 30), 12.5)


async def test_without_redis_requests_fall_back_as_always():
    call = make_call()
    router = make_router(FakeAdapter("groq", fail(LIMITED)), FakeAdapter("nvidia", *WORKS))
    answer = await router.answer(call, whole=True)
    await router.record(call.trace, answer)
    assert outcomes(call) == [("groq", "rate_limited"), ("nvidia", "ok")]


async def test_a_request_that_reached_no_provider_does_not_cost_a_round_trip(caplog):
    """A refused key is traced too."""
    await make_router(FakeAdapter("groq")).record(new_trace(), None)
    assert caplog.records == []  # each attempt to reach Redis would leave a line here
