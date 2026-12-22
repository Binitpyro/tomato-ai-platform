"""What a repair does to the budget, counted by a real Redis. Every token costs ₹1 or ₹2."""

import asyncio
from decimal import Decimal

import pytest

import gateway.main
from common.providers.base import FailureKind
from common.schemas import ChatRequest
from gateway.auth import hash_key
from gateway.budgets import counters
from tests.integration.test_redis_budgets import ask, ask_and_leave, held, spend
from tests.unit.test_gateway_fakes import (
    KEY,
    KEY_ROW,
    FakeAdapter,
    count,
    fail,
    make_app,
    make_router,
    say,
)

pytestmark = pytest.mark.integration

SCHEMA = {"type": "object", "required": ["id"], "properties": {"id": {"type": "string"}}}
WANTED = {"type": "json_schema", "json_schema": {"name": "order", "schema": SCHEMA}}
FIELDS = {"response_format": WANTED, "max_tokens": 10}


def says(text: str) -> list:
    return [say(text, "stop"), count(10, 5)]


GOOD, BAD = says('{"id": "TMT-1"}'), says('{"id": 5}')
FIRST = Decimal(10 + 2 * 5)  # what each of them costs


class TwoAnswers(FakeAdapter):
    """Plays one list of steps for the first call, and the other for the second."""

    def __init__(self, first: list, second: list) -> None:
        super().__init__("groq")
        self.answers = [first, second]
        self.asked_again = asyncio.Event()

    async def stream(self, req: ChatRequest):
        self.steps = self.answers[len(self.requests)]
        if self.requests:
            self.asked_again.set()
        async for chunk in super().stream(req):
            yield chunk


@pytest.fixture
def traces(monkeypatch) -> list:
    events: list = []
    monkeypatch.setattr(gateway.main, "emit", events.append)
    return events


def make_gateway(redis, groq: FakeAdapter, budget: object = 100_000):
    app = make_app(make_router(groq, redis=redis), redis=redis)
    row = {**KEY_ROW, "budget_inr_month": Decimal(str(budget))}
    app.state.db.keys = {hash_key(KEY): row}
    return app


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(("second", "status"), [(GOOD, 200), (BAD, 422)])
async def test_the_team_pays_for_both_answers(redis, traces, second, status, stream):
    app = make_gateway(redis, TwoAnswers(BAD, second))
    assert await ask(app, "one", stream=stream, **FIELDS) == status
    assert await spend(redis) == (2 * FIRST, 2 * FIRST, 30)
    assert traces[0].cost_inr == 2 * FIRST
    assert await held(redis) == 0


async def test_the_first_answer_is_paid_before_the_second_is_held(redis, traces):
    """At any moment, what was spent and what is held cover both answers."""
    groq = TwoAnswers(BAD, [0.5, *GOOD])
    app = make_gateway(redis, groq)
    request = asyncio.create_task(ask(app, "one", **FIELDS))
    await groq.asked_again.wait()
    assert (await spend(redis))[0] == FIRST
    assert await held(redis) > FIRST
    await request
    assert await held(redis) == 0


async def test_a_budget_that_is_too_small_for_the_repair(redis, traces):
    groq = TwoAnswers(BAD, GOOD)
    probe = make_gateway(redis, TwoAnswers([0.3, *GOOD], []))
    request = asyncio.create_task(ask(probe, "one", **FIELDS))
    await asyncio.sleep(0.15)
    needed = await held(redis)  # for the first call
    await request
    await redis.flushdb()

    # Enough for the first call, but not for a second one after the first is paid.
    app = make_gateway(redis, groq, needed + 1)
    assert await ask(app, "one", **FIELDS) == 422
    assert len(groq.requests) == 1
    assert await spend(redis) == (FIRST, FIRST, 15)
    assert await held(redis) == 0
    assert (traces[-1].cost_inr, traces[-1].repair_attempted) == (FIRST, True)


async def test_a_repair_that_fails_at_the_provider(redis, traces):
    app = make_gateway(redis, TwoAnswers(BAD, [fail(FailureKind.UNAVAILABLE)]))
    assert await ask(app, "one", **FIELDS) == 422
    assert await spend(redis) == (FIRST, FIRST, 15)
    assert await held(redis) == 0


async def test_hanging_up_during_the_repair(redis, traces):
    groq = TwoAnswers(BAD, [say("abcdefgh"), 30])
    app, leave = make_gateway(redis, groq), asyncio.Event()
    request = asyncio.create_task(ask_and_leave(app, "one", leave=leave, **FIELDS))
    await groq.asked_again.wait()
    await asyncio.sleep(0.05)
    leave.set()
    await asyncio.wait_for(request, 2)
    [trace] = traces
    assert trace.error_code == "client_disconnected"
    money, today, tokens = await spend(redis)
    assert (money, today) == (trace.cost_inr, trace.cost_inr) and money > FIRST
    assert tokens == trace.tokens_in + trace.tokens_out
    assert await held(redis) == 0


async def test_a_blocked_topic_costs_nothing(redis, traces):
    app = make_gateway(redis, TwoAnswers(GOOD, GOOD))
    row = next(iter(app.state.db.keys.values()))
    row["blocked_topics"] = ["politics"]
    messages = [{"role": "user", "content": "politics"}]
    assert await ask(app, "one", messages=messages) == 400
    assert await redis.mget(counters(traces[0])) == [None] * 3
    assert await held(redis) == 0
    assert traces[0].error_code == "blocked_topic"
