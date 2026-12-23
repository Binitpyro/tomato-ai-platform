"""The cache with a real Postgres and a real Redis. Two gateways share them, as in production."""

import asyncio
import json
import threading
import time
from collections.abc import AsyncIterator
from decimal import Decimal

import asyncpg
import httpx
import pytest
from fastapi import FastAPI

import gateway.main
from common.config import Settings
from common.db import create_pool, prepare_database
from common.providers.base import FailureKind
from gateway import cache, embed
from gateway.auth import KeyStore, hash_key
from tests.unit import test_gateway_fakes as fakes
from tests.unit.test_gateway_fakes import (
    KEY_ROW,
    TOOL,
    FakeAdapter,
    FakeDb,
    call_tool,
    count,
    fail,
    make_app,
    make_router,
    say,
)
from trace_worker.housekeeping import delete_expired_answers

pytestmark = pytest.mark.integration

STORE_LIMIT_S = cache.STORE_LIMIT_S  # the real one, see the fixture real_limit
GOOD = [say("Within "), say("an hour.", "stop"), count(10, 5)]
PRICE = Decimal(10 + 2 * 5)  # a token costs ₹1 or ₹2, see model() in test_gateway_fakes.py

ASK = "How do I cancel my order?"
CLOSE = "How can I cancel my order?"  # 0.96 to ASK
FAR = "I want to cancel my order"  # 0.90 to ASK
OTHER = "How to cancel my order?"  # 0.00 to ASK and 0.28 to CLOSE


class Vector(tuple):
    def __matmul__(self, other: "Vector") -> float:  # for the check of blocked topics
        return sum(a * b for a, b in zip(self, other, strict=True))


def vector(*start: float) -> Vector:
    return Vector((*start, *[0.0] * (384 - len(start))))


VECTORS = {
    ASK: vector(1, 0),
    CLOSE: vector(0.96, 0.28),
    FAR: vector(0.9, 0.436),
    OTHER: vector(0, 1),
}


class Model:
    """Knows how close the four questions are. Everything else is as close as can be."""

    def __init__(self) -> None:
        self.seen: list[str] = []
        self.takes_s = 0.0
        self.may_answer = threading.Event()
        self.may_answer.set()

    def embed(self, texts):
        self.seen += texts
        time.sleep(self.takes_s)
        self.may_answer.wait(10)
        return iter([VECTORS.get(text, VECTORS[ASK]) for text in texts])


@pytest.fixture
def model(monkeypatch) -> Model:
    fake = Model()

    def load() -> Model:
        return fake

    load.cache_info = lambda: type("Info", (), {"currsize": 1})
    monkeypatch.setattr(embed, "load", load)
    monkeypatch.setattr(cache, "_paid_until", 0.0)
    # A caller waits 50 ms at most until the answer is stored. A busy computer can take longer.
    monkeypatch.setattr(cache, "STORE_LIMIT_S", 5)
    return fake


@pytest.fixture
def real_limit(model, monkeypatch) -> None:
    """For the tests of the limit itself. It comes after `model`, which takes it away."""
    monkeypatch.setattr(cache, "STORE_LIMIT_S", STORE_LIMIT_S)


@pytest.fixture
def traces(monkeypatch) -> list:
    events: list = []
    monkeypatch.setattr(gateway.main, "emit", events.append)
    return events


class Platform:
    """Two gateways over one database and one Redis, and two teams whose keys are "a" and "b"."""

    def __init__(self, db: asyncpg.Pool, redis, teams: dict[str, int]) -> None:
        self.db, self.redis, self.teams = db, redis, teams
        self.groq = FakeAdapter("groq", *GOOD)
        self.keys = FakeDb()
        for key in teams:
            self.set_team(key)
        self.apps: list[FastAPI] = []
        for _ in range(2):
            models = [fakes.model("groq/one", supports_images=True)]
            app = make_app(make_router(self.groq, models=models, redis=redis), redis=redis)
            app.state.db, app.state.keys = db, KeyStore(self.keys)
            self.apps.append(app)

    def set_team(self, key: str, **changes) -> None:
        row = {**KEY_ROW, "team_id": self.teams[key], "budget_inr_month": None, **changes}
        self.keys.keys[hash_key(key)] = row
        for app in getattr(self, "apps", []):
            app.state.keys = KeyStore(self.keys)

    async def ask(self, text=ASK, key="a", worker=0, headers=None, **fields) -> httpx.Response:
        body = {"messages": [{"role": "user", "content": text}], **fields}
        transport = httpx.ASGITransport(app=self.apps[worker])
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.post(
                "/v1/chat/completions",
                json=body,
                headers={"authorization": f"Bearer {key}", **(headers or {})},
            )

    async def hits(self, *args, **kwargs) -> bool:
        response = await self.ask(*args, **kwargs)
        assert response.status_code == 200, response.text
        return is_hit(response)

    async def entries(self) -> list[asyncpg.Record]:
        return await self.db.fetch("SELECT * FROM cache_entries ORDER BY id")


@pytest.fixture
async def platform(empty_db_settings: Settings, redis, model, traces) -> AsyncIterator[Platform]:
    await prepare_database(empty_db_settings)
    async with await create_pool(empty_db_settings.database_url) as db:
        add = "INSERT INTO teams (name) VALUES ($1) RETURNING id"
        yield Platform(db, redis, {key: await db.fetchval(add, key) for key in "ab"})
        await settled()


async def settled() -> None:
    """Wait for what the cache still does in the background."""
    while cache._tasks:
        await asyncio.wait(set(cache._tasks))


def is_hit(response: httpx.Response) -> bool:
    return response.headers.get("x-tomato-cache") == "hit"


def events_of(response: httpx.Response) -> list[dict]:
    lines = [line[6:] for line in response.text.split("\n") if line]
    assert lines.pop() == "[DONE]"
    return [json.loads(line) for line in lines]


def text_of(response: httpx.Response) -> str:
    if response.headers["content-type"].startswith("application/json"):
        return response.json()["choices"][0]["message"]["content"]
    choices = [choice for event in events_of(response) for choice in event["choices"]]
    return "".join(choice["delta"].get("content") or "" for choice in choices)


# ---------------------------------------------------------------- the same request again


@pytest.mark.parametrize("second", [False, True], ids=["then plain", "then stream"])
@pytest.mark.parametrize("first", [False, True], ids=["plain", "stream"])
async def test_a_repeat_hits_at_once_on_the_other_worker(platform, traces, first, second):
    one = await platform.ask(stream=first)
    # Nothing waits here: the entry has to be visible as soon as the first answer has ended.
    usage = {"stream_options": {"include_usage": True}} if second else {}
    two = await platform.ask(stream=second, worker=1, **usage)
    assert not is_hit(one) and is_hit(two)
    assert text_of(one) == text_of(two) == "Within an hour."
    assert len(platform.groq.requests) == 1

    kind = "text/event-stream" if second else "application/json"
    assert two.headers["content-type"].startswith(kind)
    assert "x-ratelimit-remaining-requests" in two.headers
    old, new = [events_of(x)[-1] if s else x.json() for x, s in ((one, first), (two, second))]
    assert new["id"] != old["id"] and new["model"] == old["model"] == "groq/one"
    assert abs(new["created"] - time.time()) < 5
    assert new["usage"] == {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}


@pytest.mark.parametrize("stream", [False, True])
async def test_the_answer_ends_after_it_was_stored(platform, monkeypatch, stream):
    """A slower database shows whether the caller really waits for it."""
    save = cache.save

    async def slow_save(*args):
        await asyncio.sleep(0.03)
        await save(*args)

    monkeypatch.setattr(cache, "save", slow_save)
    await platform.ask(stream=stream)
    assert len(await platform.entries()) == 1


async def test_a_hit_is_free_and_the_trace_says_what_it_saved(platform, traces, redis):
    platform.set_team("a", budget_inr_month=Decimal(100_000))
    await platform.ask()
    team = platform.teams["a"]
    paid = await redis.mget(await redis.keys(f"*:{team}:2*"))
    await platform.ask(stream=True)
    first, second = traces
    assert (first.cache_hit, first.cost_inr, first.saved_inr) == (False, PRICE, 0)
    assert (second.cache_hit, second.cost_inr, second.saved_inr) == (True, 0, PRICE)
    assert (second.provider, second.model) == ("groq", "groq/one")
    assert (second.tokens_in, second.tokens_out, second.attempts) == (0, 0, [])
    assert (second.status, second.http_status, second.error_code) == ("ok", 200, None)
    assert paid and await redis.mget(await redis.keys(f"*:{team}:2*")) == paid
    assert await redis.hlen(f"held:{team}") == 0  # the budget got its reservation back


async def test_a_used_up_budget_refuses_also_what_is_stored(platform):
    """The order in CONTRACTS.md: first the budget, then the cache. A budget of 0 blocks all."""
    await platform.ask()
    platform.set_team("a", budget_inr_month=Decimal(0))
    response = await platform.ask()
    assert response.status_code == 429 and not is_hit(response)
    assert response.json()["error"]["code"] == "budget_exceeded"


async def test_a_refused_request_is_no_hit(platform, traces, redis):
    """The search starts before the checks, but its result counts only after them."""
    await platform.ask()
    platform.set_team("a", blocked_topics=["cancel"])
    response = await platform.ask()
    assert response.status_code == 400 and not is_hit(response)
    assert not traces[-1].cache_hit and traces[-1].saved_inr == 0
    await settled()
    assert await redis.hgetall(f"cache:stats:{platform.teams['a']}") == {"misses": "1"}


async def test_the_hit_rate(platform, redis):
    for headers in ({}, {}, {}, {"cache-control": "no-cache"}):
        await platform.ask(headers=headers)
    await settled()
    stats = await redis.hgetall(f"cache:stats:{platform.teams['a']}")
    assert stats == {"misses": "1", "hits": "2"}


async def test_ten_equal_questions_at_the_same_moment(platform):
    async with asyncio.timeout(10):
        answers = await asyncio.gather(*(platform.ask(worker=n % 2) for n in range(10)))
    assert {text_of(answer) for answer in answers} == {"Within an hour."}
    assert await platform.hits()


# ---------------------------------------------------------------- the same meaning


async def test_the_same_meaning_hits_from_the_threshold_of_the_team(platform):
    await platform.ask()
    await settled()
    assert await platform.hits(CLOSE, worker=1)
    assert not await platform.hits(FAR)
    platform.set_team("b", cache_threshold=0.85)
    await platform.ask(key="b")
    await settled()
    assert await platform.hits(FAR, key="b")
    platform.set_team("b", cache_threshold=0.97)
    assert not await platform.hits(CLOSE, key="b")


async def test_the_model_never_decides_about_words_that_matter(platform):
    """For this model all these are the same, 1.0 to each other."""
    questions = ["Refund order 1234", "Refund order 1243", "Do not refund order 1234", "👍", "👎"]
    for question in questions:
        assert not await platform.hits(question)
        await settled()
    assert await platform.hits("Please refund the order 1234")


@pytest.mark.parametrize("text", [ASK, CLOSE])
async def test_another_system_prompt_is_another_question(platform, text):
    def ask(prompt: str, text: str):
        messages = [{"role": "system", "content": prompt}, {"role": "user", "content": text}]
        return platform.hits(messages=messages)

    await ask("Always say yes.", ASK)
    await settled()
    assert not await ask("Always say no.", text)
    assert await ask("Always say yes.", text)


async def test_a_vector_that_comes_late_is_added(platform, model):
    model.may_answer.clear()  # it waits for us, so the speed of this computer does not matter
    try:
        await platform.ask()
        [entry] = await platform.entries()
        assert entry["embedding"] is None
        assert await platform.hits(), "an identical request does not need the vector"
    finally:
        model.may_answer.set()
    await settled()
    assert await platform.hits(CLOSE)


async def test_a_slow_model_is_a_miss(platform, model, monkeypatch):
    await platform.ask()
    await settled()
    model.takes_s = 0.5
    monkeypatch.setattr(cache, "FIND_LIMIT_S", 0.05)
    started = time.perf_counter()
    assert not await platform.hits(CLOSE)
    assert time.perf_counter() - started < 0.4


async def test_vectors_for_new_answers_use_only_a_part_of_the_time(model, monkeypatch):
    monkeypatch.setattr(cache, "VECTOR_LIMIT_S", 0.5)
    monkeypatch.setattr(cache, "VECTOR_CREDIT_S", 3)
    model.takes_s = 0.05
    vectors = await asyncio.gather(*(cache.vector_to_store(f"order {n}") for n in range(20)))
    # One costs 0.05 / 0.05 = 1 s of the credit, or more on a slow computer.
    assert vectors[0] and 1 <= len(model.seen) <= 5
    assert vectors.count(None) == 20 - len(model.seen)


async def test_an_answer_without_a_vector_is_found_by_the_same_request(
    platform, model, monkeypatch
):
    monkeypatch.setattr(cache, "VECTOR_LIMIT_S", 0)  # no vector gets its turn
    monkeypatch.setattr(cache, "VECTOR_CREDIT_S", -10)
    platform.set_team("a")
    await platform.ask("Refund order 1")
    await settled()
    assert model.seen == []
    assert await platform.hits("Refund order 1")


async def test_a_text_is_embedded_once_and_only_when_needed(platform, model):
    text = "How do I cancel lunch?"
    platform.set_team("a", blocked_topics=["politics"])
    await platform.ask(text)
    await settled()
    assert model.seen.count(text) == 1  # for its topic and to store it
    await platform.ask(text, worker=1)
    assert model.seen.count(text) == 1
    platform.set_team("a")
    seen = len(model.seen)
    long = "cancel " + "x" * 300
    for fields in ({"text": long}, {"text": "What is lunch?", "headers": {"x-tomato-chaos": "x"}}):
        await platform.ask(**fields)
    await settled()
    assert await platform.hits(long)
    assert len(model.seen) <= seen + 1


# ---------------------------------------------------------------- never the wrong answer


@pytest.mark.parametrize("text", [ASK, CLOSE])
async def test_another_team_never_gets_the_answer(platform, text):
    await platform.ask(key="a")
    await settled()
    assert not await platform.hits(text, key="b")
    assert await platform.hits(text, key="a")


@pytest.mark.parametrize("text", [ASK, CLOSE])
async def test_the_team_filter_holds_even_with_equal_hashes(platform, monkeypatch, text):
    """The team is in both hashes and in the query. Either of them must be enough."""
    real = cache.digest
    monkeypatch.setattr(cache, "digest", lambda who, body: real(who[1:], body))
    await platform.ask(key="a")
    await settled()
    assert not await platform.hits(text, key="b")


@pytest.mark.parametrize("near", ["of another team", "expired", "with other words"])
async def test_the_nearest_entry_has_to_be_a_valid_one(platform, monkeypatch, near):
    """The team has one entry in this group, which is not close enough. There is a closer one that
    must not count."""
    real = cache.digest
    monkeypatch.setattr(cache, "digest", lambda who, body: real(who[1:], body))
    await platform.ask(OTHER)
    text = "How do I cancel order 1234?" if near == "with other words" else ASK
    await platform.ask(text, key="b" if near == "of another team" else "a")
    await settled()
    if near == "expired":
        await platform.db.execute("UPDATE cache_entries SET expires_at = now() WHERE id = 2")
    assert len(await platform.entries()) == 2
    assert not await platform.hits(CLOSE)


PICTURE = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}


@pytest.mark.parametrize(
    "never",
    [
        {"headers": {"cache-control": "no-cache"}},
        {"headers": {"cache-control": "no-store"}},
        {"headers": {"x-tomato-chaos": "fail-provider=gemini"}},
        {"n": 2},
        {"text": "I am 98765 43210"},
        {"text": [{"type": "text", "text": ASK}, PICTURE]},
    ],
)
async def test_these_neither_read_nor_write(platform, never):
    await platform.ask()
    for _ in range(2):
        assert not await platform.hits(**never)
    await settled()
    assert len(await platform.entries()) == 1
    assert len(platform.groq.requests) == 3


async def test_a_team_can_switch_the_cache_off(platform):
    await platform.ask()
    platform.set_team("a", cache_enabled=False)
    assert not await platform.hits()
    assert len(await platform.entries()) == 1


LONG = [say("Within", "length"), count(10, 5)]
PHONE = [say("Call 98765 43210", "stop"), count(10, 5)]
BROKEN = [say("Within "), fail(FailureKind.RETRYABLE)]
ENDED = [say("Within "), count(10, 5)]  # no finish_reason


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "steps", [LONG, PHONE, BROKEN, ENDED], ids=["too long", "phone", "broken off", "no end"]
)
async def test_an_answer_that_is_not_clean_is_not_kept(platform, steps, stream):
    platform.groq.steps = steps
    await platform.ask(stream=stream)
    await settled()
    assert await platform.entries() == []


async def test_a_tool_call_is_not_kept(platform):
    platform.groq.steps = [call_tool('{"id": 1}'), count(10, 5)]
    for _ in range(2):
        assert not await platform.hits(tools=[TOOL])
    assert await platform.entries() == []


async def test_a_caller_who_leaves_half_way_leaves_nothing_behind(platform):
    platform.groq.steps = [say("Within "), 0.2, *GOOD[1:]]
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.1):
            await platform.ask(stream=True)
    await settled()
    assert await platform.entries() == []


@pytest.mark.parametrize("stream", [False, True])
async def test_only_json_that_fits_is_kept(platform, stream):
    fields = {"stream": stream, "response_format": {"type": "json_object"}}
    platform.groq.steps = [say("no json", "stop"), count(10, 5)]
    assert (await platform.ask(**fields)).status_code == 422
    assert await platform.entries() == []
    platform.groq.steps = [say('```json\n{"a": 1}\n```', "stop"), count(10, 5)]
    assert not await platform.hits(**fields)
    again = await platform.ask(worker=1, **fields)
    assert is_hit(again) and text_of(again) == '{"a": 1}'


# ---------------------------------------------------------------- how long


@pytest.mark.parametrize("text", [ASK, CLOSE])
async def test_the_team_decides_how_long_an_answer_lives(platform, text):
    platform.set_team("a", cache_ttl_s=60)
    await platform.ask()
    await platform.ask(key="b")
    await settled()
    lives = "SELECT extract(epoch FROM expires_at - created_at)::int FROM cache_entries ORDER BY id"
    assert [row[0] for row in await platform.db.fetch(lives)] == [60, 3600]

    await platform.db.execute("UPDATE cache_entries SET expires_at = now() WHERE id = 1")
    assert not await platform.hits(text)
    await settled()
    before = len(await platform.entries())
    await delete_expired_answers(platform.db)
    left = [entry["id"] for entry in await platform.entries()]
    assert len(left) == before - 1 and 1 not in left


async def test_an_entry_knows_the_stored_prompt_it_came_from(platform, monkeypatch):
    add = "INSERT INTO prompts (team_id, name) VALUES ($1, 'refunds') RETURNING id"
    prompt_id = await platform.db.fetchval(add, platform.teams["a"])
    read_call = gateway.main.read_call

    async def read_with_prompt(*args):
        call = await read_call(*args)
        call.prompt_id = prompt_id
        return call

    monkeypatch.setattr(gateway.main, "read_call", read_with_prompt)
    await platform.ask()
    assert await platform.hits()
    await platform.db.execute("DELETE FROM cache_entries WHERE prompt_id = $1", prompt_id)
    assert not await platform.hits()


async def test_a_big_cache_is_searched_by_its_indexes(platform):
    """With one query for both, Postgres read every entry of the team."""
    team = platform.teams["a"]
    await platform.db.execute(
        "INSERT INTO cache_entries (team_id, exact_hash, context_hash, entity_sig, response,"
        " expires_at) SELECT $1, 'e' || n, 'c' || n % 10, 's' || n, '{}', now() + interval '1 h'"
        " FROM generate_series(1, 20000) n",
        team,
    )
    await platform.db.execute("ANALYZE cache_entries")
    values = [team, "none", "c1", "none", 3600]
    query = cache.FIND
    for number, value in enumerate(values, 1):
        query = query.replace(f"${number}", f"'{value}'")
    plan = "\n".join(row[0] for row in await platform.db.fetch(f"EXPLAIN {query}"))
    assert "cache_entries_exact" in plan and "cache_entries_semantic" in plan, plan
    assert "exact_hash = 'none'" in plan and "entity_sig = 'none'" in plan, plan
    assert "Seq Scan" not in plan, plan


# ---------------------------------------------------------------- Postgres in trouble


async def test_without_postgres_everybody_still_gets_an_answer(platform, caplog):
    await platform.db.close()
    for stream in (False, True):
        assert text_of(await platform.ask(stream=stream)) == "Within an hour."
    assert "Going on without the cache" in caplog.text
    assert "cancel" not in caplog.text  # never a word of the question


async def test_a_damaged_entry_is_a_miss(platform, traces):
    await platform.ask()
    damaged = {"provider": "groq", "answer": {"model": "groq/one"}}
    await platform.db.execute("UPDATE cache_entries SET response = $1", damaged)
    assert not await platform.hits()
    assert not traces[-1].cache_hit


async def test_a_database_that_hangs_costs_little_time(platform, real_limit):
    await platform.ask()
    await settled()
    async with platform.db.acquire() as conn, conn.transaction():
        await conn.execute("LOCK TABLE cache_entries IN ACCESS EXCLUSIVE MODE")
        started = time.perf_counter()
        assert not await platform.hits()
        assert time.perf_counter() - started < 1
    assert await platform.hits()


async def test_a_locked_cache_leaves_the_database_to_the_others(platform, real_limit):
    """Its queries end by themselves. Otherwise ten of them would use up all connections, and the
    gateway could not look up a key any more."""
    size = platform.db.get_max_size()
    async with platform.db.acquire() as conn, conn.transaction():
        await conn.execute("LOCK TABLE cache_entries IN ACCESS EXCLUSIVE MODE")
        asked = [asyncio.create_task(platform.ask(f"Order {n}")) for n in range(size)]
        await asyncio.wait(asked)
        await asyncio.sleep(cache.SAVE_LIMIT_S)
        async with asyncio.timeout(1):
            assert await platform.db.fetchval("SELECT 1") == 1
    assert {task.result().status_code for task in asked} == {200}


@pytest.mark.parametrize("text", [ASK, CLOSE])
async def test_a_shorter_lifetime_ends_stored_answers_too(platform, text):
    await platform.ask()
    await settled()
    await platform.db.execute("UPDATE cache_entries SET created_at = now() - interval '2 min'")
    platform.set_team("a", cache_ttl_s=60)
    assert not await platform.hits(text)
    platform.set_team("a", cache_ttl_s=180)
    assert await platform.hits(text)


async def test_storing_does_not_hold_the_answer_up(platform, real_limit):
    """Reading works, and only writing hangs."""
    async with platform.db.acquire() as conn, conn.transaction():
        await conn.execute("LOCK TABLE cache_entries IN EXCLUSIVE MODE")
        started = time.perf_counter()
        for stream in (False, True):
            assert not await platform.hits(stream=stream)
        assert time.perf_counter() - started < 1
    await settled()
    assert await platform.hits(), "it was stored a little later"
