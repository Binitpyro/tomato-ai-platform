"""Shadow traffic and votes with a real Postgres and a real Redis. Only the providers are fakes."""

import asyncio
import json
import time
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import asyncpg
import httpx
import pytest
from fastapi import FastAPI

import gateway.main
from common.config import IST
from common.db import create_pool
from common.providers.base import FailureKind
from common.schemas import ResponseMessage, ToolCall
from gateway import cache, embed, experiments
from gateway.auth import KeyStore, hash_key
from gateway.budgets import micro
from tests.integration.test_dashboard_pages import add_trace
from tests.unit.test_gateway_fakes import (
    EMPTY,
    TOOL,
    WORKS,
    FakeAdapter,
    call_tool,
    count,
    fail,
    make_app,
    make_router,
    model,
    say,
)

pytestmark = pytest.mark.integration

LIVE, CANDIDATE = "groq/one", "nvidia/new"
AUTH = {"Authorization": "Bearer a"}
PICTURE = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}


class Shop:
    """One gateway, one team with the key "a" and the route "refunds". All of it is copied."""

    def __init__(self, pool: asyncpg.Pool, redis, team: int, monkeypatch) -> None:
        self.pool, self.redis, self.team = pool, redis, team
        self.groq, self.nvidia = FakeAdapter("groq", *WORKS), FakeAdapter("nvidia", *WORKS)
        self.traces: list = []
        monkeypatch.setattr(gateway.main, "emit", self.traces.append)
        self.app: FastAPI
        self.restart()

    def restart(self, cap: float = 1e9, **candidate) -> None:
        """A new gateway, which has asked nobody yet."""
        # The candidate is a last resort, so that only the shadow traffic asks it.
        models = [
            model(LIVE, supports_images=True),
            model(CANDIDATE, last_resort=True, supports_images=True, **candidate),
        ]
        router = make_router(self.groq, self.nvidia, models=models, redis=self.redis)
        self.app = make_app(router, redis=self.redis)
        self.app.state.settings = self.app.state.settings.model_copy(
            update={"daily_spend_cap_inr": cap}
        )
        self.app.state.db, self.app.state.keys = self.pool, KeyStore(self.pool)

    async def post(self, path: str = "/v1/chat/completions", key="a", headers=None, **body):
        if path.endswith("completions"):
            body = {"messages": [{"role": "user", "content": "hi"}], "model": "refunds"} | body
        transport = httpx.ASGITransport(app=self.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            headers = {"Authorization": f"Bearer {key}"} | (headers or {})
            return await client.post(path, content=json.dumps(body), headers=headers)

    async def results(self) -> list[asyncpg.Record]:
        """What is stored when all copies are done."""
        while experiments._shadows:
            await asyncio.wait(set(experiments._shadows))
        return await self.pool.fetch("SELECT * FROM shadow_results ORDER BY created_at")

    async def money(self) -> tuple[int, int]:
        """What the team and what all teams together have spent, in millionths of a rupee."""
        now = datetime.now(IST)
        keys = f"spend:{self.team}:{now:%Y%m}", f"spend:day:{now:%Y%m%d}"
        return tuple(int(value or 0) for value in await self.redis.mget(keys))


@pytest.fixture
async def shop(db, redis, empty_db_settings, monkeypatch) -> AsyncIterator[Shop]:
    async with await create_pool(empty_db_settings.database_url) as pool:
        team = await pool.fetchval("INSERT INTO teams (name) VALUES ('shop') RETURNING id")
        other = await pool.fetchval("INSERT INTO teams (name) VALUES ('other') RETURNING id")
        for key, owner in (("a", team), ("b", other)):
            await pool.execute(
                "INSERT INTO api_keys (team_id, key_hash, prefix, rpm) VALUES ($1, $2, 'x', 1000)",
                owner,
                hash_key(key),
            )
        await pool.execute(
            "INSERT INTO routes (team_id, name, candidate_models, shadow_model, shadow_rate)"
            " VALUES ($1, 'refunds', '{}', $2, 1)",
            team,
            CANDIDATE,
        )
        yield Shop(pool, redis, team, monkeypatch)
        for task in set(experiments._shadows):
            task.cancel()
        await asyncio.sleep(0)


# ---------------------------------------------------------------- what is copied and stored


@pytest.mark.parametrize("stream", [False, True])
async def test_a_copy_is_compared_and_charged_to_nobody_but_the_day(shop, stream):
    shop.nvidia.steps = [0.05, say("hel"), say("lo", "stop"), count(100, 7)]
    response = await shop.post(stream=stream)
    assert response.status_code == 200
    [row] = await shop.results()
    assert row["trace_id"] == response.headers["x-request-id"]
    assert (row["team_id"], row["route"]) == (shop.team, "refunds")
    assert (row["live_model"], row["candidate_model"]) == (LIVE, CANDIDATE)
    # ₹1 for a token in and ₹2 for one out: 10 + 2 * 5, and 100 + 2 * 7.
    assert (row["live_cost_inr"], row["cost_inr"]) == (Decimal(20), Decimal(114))
    assert row["live_latency_ms"] < 50 <= row["latency_ms"]
    assert (row["similarity"], row["error_code"]) == (1, None)
    assert await shop.money() == (micro(20), micro(20 + 114))
    # The trace is about the customer's request only.
    [trace] = shop.traces
    assert [attempt.model for attempt in trace.attempts] == [LIVE] and trace.cost_inr == 20


async def test_the_candidate_sees_no_personal_data(shop):
    content = "Call me at 98765 43210 about my refund"
    response = await shop.post(messages=[{"role": "user", "content": content}])
    assert response.status_code == 200
    await shop.results()
    [seen] = shop.nvidia.requests
    assert "43210" not in seen.model_dump_json() and "[PHONE_1]" in seen.messages[-1].text
    assert seen.messages == shop.groq.requests[0].messages


async def test_no_text_of_an_answer_is_stored(shop):
    shop.nvidia.steps = [say("a secret answer", "stop"), count(1, 1)]
    await shop.post()
    [row] = await shop.results()
    assert "secret" not in str(dict(row)) and "hello" not in str(dict(row))


async def test_only_the_asked_share_is_copied(shop, monkeypatch):
    draws = iter([0.09, 0.1, 0.5])
    monkeypatch.setattr(experiments, "random", SimpleNamespace(random=lambda: next(draws)))
    await shop.pool.execute("UPDATE routes SET shadow_rate = 0.1")
    for _ in range(3):
        await shop.post(headers={"Cache-Control": "no-cache"})
    assert len(await shop.results()) == 1


# ---------------------------------------------------------------- what is not copied


@pytest.mark.parametrize("kind", ["eval", "hook"])
async def test_no_copy_for_our_evals_and_the_test_hook(shop, kind):
    await shop.pool.execute("UPDATE teams SET kind = $1", kind)
    assert (await shop.post()).status_code == 200
    assert not await shop.results() and not shop.nvidia.requests


@pytest.mark.parametrize(
    "request_fields",
    [
        {"headers": {"X-Tomato-Chaos": "fail-provider=gemini"}},
        {"messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}, PICTURE]}]},
        {"model": "auto"},  # not on this route
        {"model": CANDIDATE, "headers": {"X-Tomato-Route": "refunds"}},  # it answered itself
    ],
)
async def test_requests_that_are_not_copied(shop, request_fields):
    assert (await shop.post(**request_fields)).status_code == 200
    assert not await shop.results()
    assert len(shop.nvidia.requests) == (request_fields.get("model") == CANDIDATE)


async def test_no_copy_of_an_answer_from_the_cache(shop):
    question = [{"role": "user", "content": "How do I cancel my order?"}]
    first, second = [await shop.post(messages=question) for _ in range(2)]
    assert "x-tomato-cache" not in first.headers and second.headers["x-tomato-cache"] == "hit"
    assert len(await shop.results()) == 1


@pytest.mark.parametrize("stream", [False, True])
async def test_no_copy_of_a_failed_answer(shop, stream):
    # The stream breaks after its first words; the plain request is refused by the provider.
    broken = fail(FailureKind.RETRYABLE if stream else FailureKind.CLIENT_ERROR)
    shop.groq.steps = [say("hel"), broken] if stream else [broken]
    await shop.post(stream=stream)
    assert not await shop.results() and not shop.nvidia.requests


async def test_a_candidate_that_cannot_do_the_job_is_not_asked(shop):
    shop.restart(supports_tools=False)
    shop.groq.steps = [call_tool("{}"), count(1, 1)]
    assert (await shop.post(tools=[TOOL])).status_code == 200
    assert not await shop.results() and not shop.nvidia.requests
    assert (await shop.money())[1] == micro(3)


# ---------------------------------------------------------------- it never disturbs customers


@pytest.mark.parametrize(
    ("steps", "error"),
    [
        ([30], "timeout"),
        ([say("hel"), 30], "timeout"),
        ([0.3, *WORKS], None),
        ([fail(FailureKind.RETRYABLE)], "retryable"),
        ([fail(FailureKind.RATE_LIMITED)], "rate_limited"),
        (EMPTY, "unavailable"),
    ],
)
async def test_a_bad_candidate_changes_nothing_for_customers(shop, steps, error):
    shop.restart(first_byte_timeout_s=0.5)
    shop.nvidia.steps = steps
    started = time.monotonic()
    response = await shop.post()
    assert time.monotonic() - started < 0.25
    assert response.json()["choices"][0]["message"]["content"] == "hello"
    [row] = await shop.results()
    assert (row["error_code"], row["similarity"] is None) == (error, error is not None)
    # Hidden reasoning of an empty answer cost tokens. Everything else that failed is free.
    price = {None: 20, "unavailable": 100}.get(error, 0)
    assert row["cost_inr"] == price
    assert await shop.money() == (micro(20), micro(20 + price))
    # The router must not hear of it, or customers would be sent elsewhere.
    assert not await shop.redis.keys("cb:nvidia") and not await shop.redis.keys("cool:nvidia*")
    assert shop.nvidia.closed == 1


async def test_a_few_at_once_and_the_rest_is_dropped(shop):
    shop.nvidia.steps = [0.5, *WORKS]
    answers = [await shop.post(headers={"Cache-Control": "no-cache"}) for _ in range(7)]
    assert [answer.status_code for answer in answers] == [200] * 7
    assert len(await shop.results()) == len(shop.nvidia.requests) == experiments.MAX_SHADOWS
    await shop.post(headers={"Cache-Control": "no-cache"})
    assert len(await shop.results()) == experiments.MAX_SHADOWS + 1, "there is room again"


@pytest.mark.parametrize("limit", ["rpm_limit", "rpd_limit"])
async def test_half_of_the_free_requests_stay_for_customers(shop, limit):
    shop.restart(**{limit: 5})
    for _ in range(4):
        await shop.post(headers={"Cache-Control": "no-cache"})
        await shop.results()
    assert len(shop.nvidia.requests) == 2
    assert (await shop.money())[1] == micro(4 * 20 + 2 * 20), "what was not asked is not charged"


async def test_the_daily_cap_holds_for_copies_too(shop):
    # One copy is held back at more than ₹4,000: at most 2,048 tokens for ₹2 each, and the prompt.
    shop.nvidia.steps = [0.2, *WORKS]
    shop.restart(cap=9500)
    await asyncio.gather(*(shop.post(headers={"Cache-Control": "no-cache"}) for _ in range(4)))
    rows = await shop.results()
    assert len(rows) == len(shop.nvidia.requests) < 4, "together they would pass the cap"
    assert (await shop.money())[1] == micro(4 * 20 + len(rows) * 20)


async def test_no_copies_without_redis(shop, monkeypatch):
    async def away(work, **_):
        work.close()

    monkeypatch.setattr(experiments, "redis_or_none", away)
    assert (await shop.post()).status_code == 200
    assert not await shop.results() and not shop.nvidia.requests


# ---------------------------------------------------------------- how close two answers are


def message(content: str | None = None, *calls: tuple[str, str]) -> ResponseMessage:
    made = [
        ToolCall(id=str(number), function={"name": name, "arguments": arguments})
        for number, (name, arguments) in enumerate(calls)
    ]
    return ResponseMessage(content=content, tool_calls=made or None)


ORDER = ("get_order", '{"id": 1, "full": true}')


@pytest.mark.parametrize(
    ("one", "other", "expected"),
    [
        (message(None, ORDER), message("", ("get_order", '{"full":true,"id":1}')), 1),
        (message(None, ORDER), message(None, ("get_order", '{"id": 2, "full": true}')), 0),
        (message(None, ORDER), message(None, ("refund", ORDER[1])), 0),
        (message(None, ORDER), message(None, ORDER, ORDER), 0),
        (message(None, ORDER), message("Your order is late."), 0),
        (message(None, ("f", "{broken")), message(None, ("f", "{broken")), 1),
        (message(" Hello "), message("Hello"), 1),
        (message("Hello"), message("Goodbye"), None),  # there is no embedding model here
    ],
)
async def test_similarity(one, other, expected):
    assert await experiments.similarity_of(one, other) == expected


async def test_texts_are_compared_by_their_meaning_and_only_their_beginning(monkeypatch):
    seen = []

    async def vector_of(text: str) -> str:
        seen.append(text)
        return "[1.0,0.0]" if text.startswith("a") else "[0.6,0.8]"

    monkeypatch.setattr(cache, "vector_to_store", vector_of)
    found = await experiments.similarity_of(message("a" * 5000), message("b" * 5000))
    assert found == pytest.approx(0.6)
    assert [len(text) for text in seen] == [experiments.COMPARED_CHARS] * 2
    assert embed.SHORT_CHARS < experiments.COMPARED_CHARS


# ---------------------------------------------------------------- votes

VOTED, UNKNOWN = "a" * 32, "b" * 32


async def votes(shop) -> list[tuple]:
    rows = await shop.pool.fetch("SELECT team_id, trace_id, score FROM feedback")
    return [tuple(row) for row in rows]


async def vote(shop, trace_id=VOTED, score=1, key="a") -> httpx.Response:
    return await shop.post("/v1/feedback", key, trace_id=trace_id, score=score)


async def test_the_last_vote_counts(shop, db):
    await add_trace(db, VOTED, datetime.now(IST), team_id=shop.team)
    response = await vote(shop)
    assert (response.status_code, response.json()) == (200, {"trace_id": VOTED, "score": 1})
    assert (await vote(shop, score=-1)).status_code == 200
    assert await votes(shop) == [(shop.team, VOTED, -1)]


async def test_nobody_votes_on_what_is_not_theirs(shop, db, monkeypatch):
    monkeypatch.setattr(experiments, "WAIT_FOR_TRACE_S", 0)
    await add_trace(db, VOTED, datetime.now(IST), team_id=shop.team)
    strange, unknown = await vote(shop, key="b"), await vote(shop, UNKNOWN)
    assert strange.status_code == unknown.status_code == 404
    assert strange.json() == unknown.json(), "it must not tell that this request exists"
    assert (await vote(shop, key="wrong")).status_code == 401
    assert await votes(shop) == []


async def test_a_vote_can_be_faster_than_its_trace(shop, db):
    waiting = asyncio.create_task(vote(shop))
    await asyncio.sleep(0.7)
    await add_trace(db, VOTED, datetime.now(IST) - timedelta(seconds=1), team_id=shop.team)
    assert (await waiting).status_code == 200
    assert await votes(shop) == [(shop.team, VOTED, 1)]


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"trace_id": VOTED},
        {"trace_id": VOTED, "score": 0},
        {"trace_id": VOTED, "score": 5},
        {"trace_id": VOTED, "score": "up"},
        {"trace_id": "a\0" * 16, "score": 1},
        {"trace_id": ["a"], "score": 1},
    ],
)
async def test_a_vote_that_makes_no_sense_is_a_400(shop, body):
    response = await shop.post("/v1/feedback", **body)
    assert (response.status_code, response.json()["error"]["code"]) == (400, "invalid_request")


async def test_votes_count_for_the_requests_per_minute(shop, db):
    await add_trace(db, VOTED, datetime.now(IST), team_id=shop.team)
    await shop.pool.execute("UPDATE api_keys SET rpm = 2")
    assert [(await vote(shop)).status_code for _ in range(3)] == [200, 200, 429]
