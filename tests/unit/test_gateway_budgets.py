"""What a caller reads about a budget, and what happens without Redis. The counting is tested with
a real Redis, in tests/integration/test_redis_budgets.py."""

from datetime import datetime
from decimal import Decimal

import httpx
import pytest
from starlette.datastructures import Headers
from test_gateway_fakes import (
    AUTH,
    HELLO,
    KEY_ROW,
    WORKS,
    FakeAdapter,
    make_app,
    make_router,
    model,
    redis_away,
)

import gateway.main
from common.config import IST
from common.errors import GatewayError
from common.schemas import ChatRequest
from common.trace import new_trace
from gateway import budgets
from gateway.auth import Caller
from gateway.router import Call


class Redis:
    """Always gives the same answer to the reserve script."""

    def __init__(self, *answer) -> None:
        self.answer = answer

    async def eval(self, *_):
        return self.answer


def call(**key) -> Call:
    trace = new_trace(team_id=3)
    trace.started_at = datetime(2026, 12, 31, 23, 59, tzinfo=IST)
    caller = Caller(**{**KEY_ROW, **key})
    return Call(ChatRequest(messages=HELLO, max_tokens=10), caller, Headers(), trace)


@pytest.mark.parametrize(
    ("answer", "key", "words"),
    [
        (("money", 2_500_000), {}, ["₹50 a month", "₹2.5 of it", "2027-01-01 at 00:00 IST"]),
        # An answer longer than we assumed can take a team below zero.
        (("money", -7), {"budget_inr_month": Decimal(0)}, ["₹0 a month", "₹0 of it"]),
        (("tokens", 5), {"budget_tokens_month": 900}, ["900 tokens a month", "5 of", "2027-01-01"]),
        (("day", 0), {}, ["All teams", "₹500", "2027-01-01"]),
        (("day", 0), {"kind": "hook"}, ["All teams", "₹1000"]),
    ],
)
async def test_the_message_names_the_limit_its_value_and_when_it_resets(answer, key, words):
    with pytest.raises(GatewayError) as caught:
        await budgets.reserve(Redis(*answer), call(**key), [model("groq/one")], 500.0)
    assert (caught.value.status, caught.value.code) == (429, "budget_exceeded")
    assert [word for word in words if word not in caught.value.message] == []


@pytest.mark.parametrize(
    ("amount", "expected"),
    [(Decimal("0.000001"), 1), (Decimal("99999999.999999"), 99_999_999_999_999), (0.1, 100_000)],
)
def test_money_becomes_a_whole_number_without_rounding(amount, expected):
    assert budgets.micro(amount) == expected


async def test_when_nobody_can_answer_nothing_is_held():
    request = call(budget_inr_month=Decimal(0))
    await budgets.reserve(Redis("money", 0), request, [], 500.0)  # the router explains why
    assert request.max_cost_inr is None


async def test_without_redis_there_is_no_budget():
    request = call(budget_inr_month=Decimal(0))
    await budgets.reserve(redis_away(), request, [model("groq/one")], 0)
    assert request.max_cost_inr is None  # so every model may answer
    await budgets.settle(redis_away(), request.trace)


async def test_the_trace_is_emitted_even_when_settling_fails(monkeypatch):
    async def broken(*_):
        raise RuntimeError

    traces: list = []
    monkeypatch.setattr(gateway.main, "emit", traces.append)
    monkeypatch.setattr(budgets, "settle", broken)
    app = make_app(make_router(FakeAdapter("groq", *WORKS)))
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        await client.post("/v1/chat/completions", json={"messages": HELLO}, headers=AUTH)
    assert [trace.cost_inr for trace in traces] == [20]
