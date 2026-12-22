"""Budgets, counted by a real Redis. KEY_ROW is team 3; the fake models cost rupees per token."""

import asyncio
import json
from collections import Counter
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from redis.asyncio import Redis
from starlette.datastructures import Headers

import gateway.main
from common.config import IST
from common.errors import GatewayError
from common.providers.base import FailureKind
from common.schemas import ChatRequest
from common.trace import new_trace
from gateway import budgets
from gateway.auth import Caller, hash_key
from gateway.router import Call
from tests.unit.test_gateway_fakes import (
    AUTH,
    HELLO,
    KEY,
    KEY_ROW,
    WORKS,
    FakeAdapter,
    fail,
    make_app,
    make_router,
    model,
    say,
)

pytestmark = pytest.mark.integration

ONE = model("groq/one")
CHEAP = model("groq/cheap", inr_per_1m_in=Decimal(1000), inr_per_1m_out=Decimal(2000))
CAP = 1e9  # a daily cap that is never reached
NOON = datetime(2026, 12, 22, 12, 0, tzinfo=IST)


def new_call(budget: object = None, *, at: datetime = NOON, **key) -> Call:
    """A request of team 3 that allows 10 output tokens."""
    budget = None if budget is None else Decimal(str(budget))
    caller = Caller(**{**KEY_ROW, "budget_inr_month": budget, **key})
    trace = new_trace(team_id=caller.team_id)
    trace.started_at = at
    return Call(ChatRequest(messages=HELLO, max_tokens=10), caller, Headers(), trace)


PRICE = new_call().worst_cost_inr(ONE)
TOKENS = sum(new_call().worst_tokens)


async def reserved(redis: Redis, call: Call, models=(ONE,), cap: float = CAP) -> bool:
    try:
        await budgets.reserve(redis, call, models, cap)
    except GatewayError as error:
        assert error.code == "budget_exceeded"
        return False
    assert call.max_cost_inr is not None
    return True


async def pay(redis: Redis, call: Call, cost: object, tokens: int = TOKENS) -> None:
    call.trace.cost_inr, call.trace.tokens_in = Decimal(str(cost)), tokens
    await budgets.settle(redis, call.trace)


async def held(redis: Redis) -> Decimal:
    """What the holds of team 3 add up to, in rupees."""
    holds = await redis.hvals("held:3")
    return sum((Decimal(hold.split()[1]) for hold in holds), Decimal(0)) / budgets.MILLION


# ---------------------------------------------------------------- reserve


@pytest.fixture
async def other_redis(redis) -> AsyncIterator[Redis]:
    """A second client, as a second gateway worker has."""
    wanted = ("host", "port", "db", "decode_responses")
    options = {name: redis.connection_pool.connection_kwargs[name] for name in wanted}
    async with Redis(**options) as client:
        yield client


async def test_parallel_requests_cannot_hold_more_than_the_budget(redis, other_redis):
    """R7, on two workers."""
    clients = (redis, other_redis)
    budget = PRICE * Decimal("5.5")
    calls = [new_call(budget) for _ in range(50)]
    outcomes = await asyncio.gather(
        *(reserved(clients[i % 2], call) for i, call in enumerate(calls))
    )
    assert Counter(outcomes) == {True: 5, False: 45}
    assert await held(redis) == 5 * PRICE

    # The dearest possible answers, and at the same moment 50 more requests.
    running = [call for call, ok in zip(calls, outcomes, strict=True) if ok]
    late = await asyncio.gather(
        *(pay(redis, call, PRICE) for call in running),
        *(reserved(other_redis, new_call(budget)) for _ in range(50)),
    )
    assert late.count(True) == 0
    assert int(await redis.get("spend:3:202612")) == 5 * budgets.micro(PRICE)
    assert await held(redis) == 0


async def test_it_holds_the_dearest_price_that_still_fits(redis):
    """The dear model fits once. Of the rest each request holds only what the cheap model costs."""
    cheap = new_call().worst_cost_inr(CHEAP)
    first, second = new_call(PRICE + 8), new_call(PRICE + 8)
    assert await reserved(redis, first, [CHEAP, ONE]) and first.max_cost_inr == PRICE
    assert await reserved(redis, second, [CHEAP, ONE]) and second.max_cost_inr == cheap
    assert await held(redis) == PRICE + cheap
    # Both had short answers, so the money is back.
    await pay(redis, first, 1)
    await pay(redis, second, 1)
    third = new_call(PRICE + 8)
    assert await reserved(redis, third, [CHEAP, ONE]) and third.max_cost_inr == PRICE


@pytest.mark.parametrize("budget", [0, "0.000001"])
async def test_no_money_refuses_everything(redis, budget):
    assert not await reserved(redis, new_call(budget))
    free = model("local/free", inr_per_1m_in=Decimal(0), inr_per_1m_out=Decimal(0))
    assert await reserved(redis, new_call(budget), [free]) is (budget != 0)


async def test_no_budget_means_no_cap_but_the_spend_is_counted(redis):
    for _ in range(3):
        call = new_call(None)
        assert await reserved(redis, call) and call.max_cost_inr == PRICE
        await pay(redis, call, "1000000.000001")
    assert await redis.get("spend:3:202612") == "3000000000003"


async def test_the_token_budget_works_the_same_way(redis):
    def call() -> Call:
        return new_call(None, budget_tokens_month=2 * TOKENS)

    first = call()
    assert await reserved(redis, first)
    assert await reserved(redis, call())
    assert not await reserved(redis, call())
    await pay(redis, first, 1, tokens=1)
    assert not await reserved(redis, call())  # one token too few
    assert await redis.get("tok:3:202612") == "1"
    assert not await reserved(redis, new_call(None, budget_tokens_month=0))
    # Every choice is an answer of its own.
    many = new_call(None, budget_tokens_month=1 + 3 * TOKENS)
    many.req.n = 128
    assert not await reserved(redis, many)


async def test_a_hold_that_expired_is_free_again(redis, monkeypatch):
    """The gateway that made it was killed, so nobody settles it."""
    monkeypatch.setattr(budgets, "HOLD_S", 1)
    assert await reserved(redis, new_call(2 * PRICE))
    monkeypatch.undo()
    assert await reserved(redis, new_call(2 * PRICE))
    assert not await reserved(redis, new_call(2 * PRICE))
    await asyncio.sleep(1.1)
    assert await reserved(redis, new_call(2 * PRICE))
    assert await held(redis) == 2 * PRICE
    assert 60 < await redis.ttl("held:3") <= budgets.HOLD_S


# ---------------------------------------------------------------- days and months


async def test_the_month_changes_at_midnight_in_india(redis):
    """R29. The new year starts there while it is still 18:30 in UTC."""
    midnight = datetime(2027, 1, 1, tzinfo=IST)
    before, after = midnight - timedelta(seconds=1), midnight
    old = new_call(PRICE, at=before)
    assert await reserved(redis, old)
    await pay(redis, old, PRICE)
    assert not await reserved(redis, new_call(PRICE, at=before))
    new = new_call(PRICE, at=after)
    assert await reserved(redis, new)
    await pay(redis, new, 1)
    assert {key: await redis.get(key) for key in sorted(await redis.keys())} == {
        "spend:3:202612": str(budgets.micro(PRICE)),
        "spend:3:202701": "1000000",
        "spend:day:20261231": str(budgets.micro(PRICE)),
        "spend:day:20270101": "1000000",
        "tok:3:202612": str(TOKENS),
        "tok:3:202701": str(TOKENS),
    }
    # Every counter outlives its month, and none stays for ever.
    ttls = [await redis.ttl(key) for key in await redis.keys()]
    assert all(31 * 86400 < ttl <= budgets.KEEP_COUNTERS_S for ttl in ttls)
    assert new_trace().started_at.tzinfo is IST


@pytest.mark.parametrize(
    ("spent", "allowed"),
    [
        (99, {"normal", "eval", "hook"}),
        (100, {"hook"}),
        (199, {"hook"}),
        (200, set()),
    ],
)
async def test_the_daily_cap_stops_our_own_teams_before_the_graders(redis, spent, allowed):
    """R14. It counts all teams together, so here another team has spent the money."""
    other = new_call(None, team_id=4)
    await pay(redis, other, spent)
    kinds = ("normal", "eval", "hook")
    passed = {kind for kind in kinds if await reserved(redis, new_call(kind=kind), cap=100.0)}
    assert passed == allowed


# ---------------------------------------------------------------- the whole way through the app


@pytest.fixture
def traces(monkeypatch) -> list:
    events: list = []
    monkeypatch.setattr(gateway.main, "emit", events.append)
    return events


ODD = {"inr_per_1m_in": Decimal("123456.789"), "inr_per_1m_out": Decimal("765432.123")}
DEAD = [fail(FailureKind.RETRYABLE)]
STEPS = {
    "good": WORKS,
    "broken": [say("hel"), *DEAD],  # after its first word
    "slow": [say("hel"), 30],
    "dead": DEAD,
}


def make_gateway(redis: Redis, budget: object, steps: dict = STEPS):
    """One worker, with a model for everything that can happen to an answer."""
    models = [model(f"groq/{name}", **ODD) for name in steps]
    router = make_router(FakeAdapter("groq", by_model=steps), models=models, redis=redis)
    app = make_app(router, redis=redis)
    row = {**KEY_ROW, "rpm": 1000, "budget_inr_month": Decimal(str(budget))}
    app.state.db.keys = {hash_key(KEY): row}
    return app


async def ask(app, name: str = "good", **fields) -> int:
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    body = {"model": f"groq/{name}", "messages": HELLO, "max_tokens": 20, **fields}
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return (await client.post("/v1/chat/completions", json=body, headers=AUTH)).status_code


async def ask_and_leave(app, name: str, *, leave: asyncio.Event | None = None, **fields) -> None:
    """Hang up when `leave` is set, or else with the first byte of the answer."""
    gone = leave or asyncio.Event()
    body = {"model": f"groq/{name}", "messages": HELLO, "max_tokens": 20, **fields}
    messages = [{"type": "http.request", "body": json.dumps(body).encode()}]
    scope = {
        "type": "http",
        "asgi": {"spec_version": "2.3"},
        "method": "POST",
        "path": "/v1/chat/completions",
        "query_string": b"",
        "headers": [(b"authorization", AUTH["authorization"].encode())],
    }

    async def receive():
        if messages:
            return messages.pop()
        await gone.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message.get("body"):
            gone.set()

    await app(scope, receive, send)


async def spend(redis: Redis) -> tuple[Decimal, Decimal, int]:
    """Money of team 3 this month, money of everybody today, and the team's tokens."""
    keys = budgets.counters(new_trace(team_id=3))
    money, tokens, today = [int(value or 0) for value in await redis.mget(keys)]
    return Decimal(money) / budgets.MILLION, Decimal(today) / budgets.MILLION, tokens


async def test_redis_and_the_traces_agree_after_a_mixed_burst(redis, other_redis, traces):
    """Whole, streamed, broken off by the provider or by the caller, answered by the second model,
    and refused, on two workers at once."""
    budget = 100  # one request holds about ₹17, so not all of them fit at the same time
    workers = [make_gateway(client, budget) for client in (redis, other_redis)]
    kinds = [
        lambda app: ask(app),
        lambda app: ask(app, stream=True),
        lambda app: ask(app, "broken", stream=True),
        lambda app: ask_and_leave(app, "slow", stream=True),
        lambda app: ask(app, "dead"),
    ]
    await asyncio.gather(*(kinds[n % 5](workers[n % 2]) for n in range(40)))
    for kind in kinds:  # and each of them once more, when there is room
        await kind(workers[0])

    cost = sum(trace.cost_inr for trace in traces)
    tokens = sum(trace.tokens_in + trace.tokens_out for trace in traces)
    assert await spend(redis) == (cost, cost, tokens)
    assert 0 < cost <= budget
    assert await held(redis) == 0
    assert len(traces) == 45
    outcomes = {(trace.status, trace.error_code) for trace in traces}
    assert outcomes == {
        ("ok", None),
        ("partial", "provider_unavailable"),
        ("partial", "client_disconnected"),
        ("error", "budget_exceeded"),
    }


async def test_a_request_that_the_router_refuses_pays_nothing(redis, traces):
    app = make_gateway(redis, 100, {"dead": DEAD})
    assert await ask(app, "dead") == 502
    assert await held(redis) == 0
    assert await spend(redis) == (0, 0, 0)
    assert await redis.keys("spend:*") == []


@pytest.mark.parametrize("stream", [False, True])
async def test_hanging_up_while_the_money_is_being_held(redis, traces, monkeypatch, stream):
    """The hold is made, but its caller is gone before the provider was asked."""
    leave = asyncio.Event()
    real = budgets.reserve

    async def slow(*args) -> None:
        await real(*args)
        assert await held(redis) > 0
        leave.set()
        await asyncio.sleep(0.05)

    monkeypatch.setattr(budgets, "reserve", slow)
    app = make_gateway(redis, 100, {"slow": [30, *WORKS]})
    await asyncio.wait_for(ask_and_leave(app, "slow", leave=leave, stream=stream), 5)
    assert [(trace.http_status, trace.cost_inr) for trace in traces] == [(499, 0)]
    assert await held(redis) == 0
    assert await spend(redis) == (0, 0, 0)


async def test_a_hold_that_nobody_heard_about_is_given_back(redis, traces, monkeypatch):
    """Redis ran the script, but its answer came too late for redis_or_none()."""

    async def too_late(work, always_ask=False):
        await work
        return None

    real = budgets.reserve

    async def reserve(*args) -> None:
        with monkeypatch.context() as patch:
            patch.setattr(budgets, "redis_or_none", too_late)
            await real(*args)
        assert await held(redis) > 0

    monkeypatch.setattr(budgets, "reserve", reserve)
    assert await ask(make_gateway(redis, 100)) == 200
    assert await held(redis) == 0
    assert (await spend(redis))[0] == traces[0].cost_inr > 0


async def test_a_dear_model_does_not_answer_when_only_a_cheap_one_fits(redis, traces):
    adapter = FakeAdapter("groq", *WORKS)
    app = make_app(make_router(adapter, models=[ONE, CHEAP], redis=redis), redis=redis)
    app.state.db.keys = {hash_key(KEY): {**KEY_ROW, "budget_inr_month": Decimal(1)}}
    assert await ask(app, "one", max_tokens=10) == 200
    assert [request.model for request in adapter.requests] == ["cheap"]


async def test_who_hangs_up_before_a_whole_answer_is_complete_pays_for_what_was_written(
    redis, traces
):
    app = make_gateway(redis, 100, {"long": [say("a" * 40), 30]})
    leave = asyncio.Event()
    asyncio.get_running_loop().call_later(0.2, leave.set)
    await asyncio.wait_for(ask_and_leave(app, "long", leave=leave), 5)
    [trace] = traces
    assert trace.http_status == 499 and trace.usage_estimated
    assert (await spend(redis))[0] == trace.cost_inr > 0
    assert await held(redis) == 0


async def test_a_deploy_that_cuts_a_request_off_leaves_a_trace_and_no_hold(redis, traces):
    app = make_gateway(redis, 100, {"slow": [30, *WORKS]})
    request = asyncio.create_task(ask(app, "slow"))
    await asyncio.sleep(0.2)
    assert await held(redis) > 0
    request.cancel()
    await asyncio.wait([request])
    assert [(trace.status, trace.cost_inr) for trace in traces] == [("error", 0)]
    assert await held(redis) == 0
