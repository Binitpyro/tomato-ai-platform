"""The refund agent as a service: its key, its limits and its API, with real stores.

The gateway is the real one as well. Only the provider plays a script.
"""

import asyncio
import html
import json
import re
from collections.abc import AsyncIterator
from decimal import Decimal
from functools import partial

import asyncpg
import httpx
import openai
import pytest

import gateway.main
import refund_agent.main as service
from common.config import Settings
from common.db import create_pool
from common.trace import TraceEvent
from eval_runner.refunds import TEAM
from gateway.auth import KeyStore, hash_key
from gateway.hooks import address_of
from gateway.main import build_app
from gateway.prompts import PromptStore
from refund_agent.agent import BUDGET_INR, KEY_NAME, KEY_RPM
from tests.unit.test_agent_loop import (
    FIND,
    LATE,
    MY_NUMBER,
    ScriptedModel,
    check,
    final,
    pay,
)
from tests.unit.test_gateway_fakes import make_router, redis_away
from tests.unit.test_gateway_fakes import model as priced

pytestmark = pytest.mark.integration

REFUND = [[FIND], [check(LATE, "late")], [pay(LATE, 215)], final("partial", 215, "₹215 is yours.")]


@pytest.fixture
async def pool(db, empty_db_settings: Settings) -> AsyncIterator[asyncpg.Pool]:
    async with await create_pool(empty_db_settings.database_url) as pool:
        yield pool


@pytest.fixture
def traces(monkeypatch) -> list[TraceEvent]:
    events: list[TraceEvent] = []
    monkeypatch.setattr(gateway.main, "emit", events.append)
    return events


@pytest.fixture
def model() -> ScriptedModel:
    return ScriptedModel(*REFUND)


@pytest.fixture
async def visitor(
    pool, redis, model, traces, empty_db_settings: Settings, monkeypatch
) -> AsyncIterator[httpx.AsyncClient]:
    """A browser in front of the agent, which stands in front of the gateway."""
    gate = build_app(empty_db_settings)
    gate.state.settings, gate.state.db, gate.state.redis = empty_db_settings, pool, redis
    gate.state.keys, gate.state.prompts = KeyStore(pool), PromptStore(pool)
    cheap = priced("groq/one", inr_per_1m_in=Decimal(15), inr_per_1m_out=Decimal(32))
    gate.state.router = make_router(model, models=[cheap], redis=redis)
    app = service.app
    app.state.db, app.state.redis = pool, redis
    async with httpx.AsyncClient(transport=httpx.ASGITransport(gate)) as to_gateway:
        client = partial(openai.AsyncOpenAI, http_client=to_gateway)
        monkeypatch.setattr(service.openai, "AsyncOpenAI", client)
        transport = httpx.ASGITransport(app, raise_app_exceptions=False)
        async with (
            service.lifespan(app),
            httpx.AsyncClient(transport=transport, base_url="http://test") as visitor,
        ):
            yield visitor


async def send(visitor: httpx.AsyncClient, message: str = MY_NUMBER, **more) -> httpx.Response:
    return await visitor.post("/api/chat", json={"message": message, **more})


def code_of(response: httpx.Response) -> tuple[int, str]:
    return response.status_code, response.json()["error"]["code"]


async def valid_keys(pool) -> list[str]:
    rows = await pool.fetch(
        "SELECT prefix FROM api_keys k JOIN teams t ON t.id = team_id"
        " WHERE t.name = $1 AND revoked_at IS NULL ORDER BY k.id",
        TEAM,
    )
    return [row["prefix"] for row in rows]


# ---------------------------------------------------------------- one refund


async def test_one_message_becomes_a_refund(visitor, model, traces, pool, redis):
    answer = (await send(visitor)).raise_for_status().json()
    steps = answer.pop("steps")
    session = answer.pop("session")
    assert answer == {
        "decision": "partial",
        "amount_inr": 215,
        "reason": "It came 45 minutes late, so we refund half.",
        "customer_message": "₹215 is yours.",
    }
    kinds = [step["type"] for step in steps]
    assert kinds == ["message", "model", "tool", "model", "tool", "model", "tool", "model"]
    assert {trace.session_id for trace in traces} == {session}
    # Letters only, so the traces do not hide a part of it as a phone number.
    assert re.fullmatch(r"chat-[a-z]{20}", session)

    # The number is nowhere but in the answer to the customer.
    stored = [str(await pool.fetch(f"SELECT * FROM {name}")) for name in ("api_keys", "teams")]
    for key in [key async for key in redis.scan_iter()]:
        stored += [key, str(await redis.dump(key) if await redis.type(key) != "string" else "")]
    outside = "".join([model.seen, *(trace.to_json() for trace in traces), *stored])
    # The whole number: the digits of a measured time can contain 10001 by chance.
    assert not re.search(r"90000\W?10001", outside)
    assert "90000 10001" in json.dumps(steps)


async def test_the_same_steps_arrive_one_by_one(visitor):
    whole = (await send(visitor, session="one")).json()
    response = await send(visitor, session="two", stream=True)
    assert response.headers["content-type"].startswith("text/event-stream")
    events = [json.loads(line[6:]) for line in response.text.split("\n\n") if line]
    # The script was used up by the first chat, so only the shape can be compared.
    assert events[0]["type"] == "message" and events[0]["session"] == "two"
    assert events[-1]["type"] == "result" and events[-1]["session"] == "two"
    assert whole.keys() - {"steps"} == events[-1].keys() - {"type"}


async def test_an_error_in_a_stream_has_the_usual_shape(visitor, model):
    model.script = ["no JSON"]
    response = await send(visitor, stream=True)
    last = json.loads(response.text.strip().split("\n\n")[-1][6:])
    assert last["error"]["code"] == "schema_validation_failed"
    assert code_of(await send(visitor)) == (422, "schema_validation_failed")


# ---------------------------------------------------------------- the key and the team


async def test_the_team_has_limits_and_every_start_makes_a_new_key(visitor, pool):
    team = await pool.fetchrow("SELECT * FROM teams WHERE name = $1", TEAM)
    assert (team["kind"], team["budget_inr_month"]) == ("normal", BUDGET_INR)
    assert await pool.fetchval("SELECT max(rpm) FROM api_keys") == KEY_RPM
    assert await valid_keys(pool) == [KEY_NAME]

    # What an admin has set stays, and so does a key that somebody else uses.
    await pool.execute("UPDATE teams SET budget_inr_month = 7 WHERE id = $1", team["id"])
    await pool.execute(
        "INSERT INTO api_keys (team_id, key_hash, prefix, rpm) VALUES ($1, 'h', 'tomato-12345', 5)",
        team["id"],
    )
    await service.app.state.agent._llm.new_key()
    assert await valid_keys(pool) == ["tomato-12345", KEY_NAME]
    assert await pool.fetchval("SELECT budget_inr_month FROM teams WHERE name = $1", TEAM) == 7


async def test_a_revoked_key_is_replaced_once(visitor, pool, model):
    model.script = [final("ask", 0, "Your number, please?")]
    await pool.execute("UPDATE api_keys SET revoked_at = now()")
    answers = await asyncio.gather(*(send(visitor, "hi", session=f"s{n}") for n in range(5)))
    assert [answer.status_code for answer in answers] == [200] * 5
    assert await pool.fetchval("SELECT count(*) FROM api_keys") == 2
    llm = service.app.state.agent._llm
    good = await pool.fetchval("SELECT key_hash FROM api_keys WHERE revoked_at IS NULL")
    assert good == hash_key(llm._client.api_key)


async def test_an_empty_budget_stops_the_agent_with_a_friendly_text(visitor, pool, model):
    await pool.execute("UPDATE teams SET budget_inr_month = 0 WHERE name = $1", TEAM)
    response = await send(visitor)
    assert code_of(response) == (429, "budget_exceeded")
    assert "next month" in response.text
    assert model.requests == []


# ---------------------------------------------------------------- limits for visitors


async def test_a_visitor_can_send_ten_messages_a_minute(visitor, model):
    model.script = [final("ask")]

    async def from_address(address: str) -> int:
        body = {"message": "hi"}
        headers = {"X-Forwarded-For": f"1.1.1.1, {address}"}  # only the last one is Caddy's
        return (await visitor.post("/api/chat", json=body, headers=headers)).status_code

    codes = [await from_address("10.0.0.1") for _ in range(service.MESSAGES_PER_MINUTE + 2)]
    assert codes == [200] * service.MESSAGES_PER_MINUTE + [429, 429]
    assert await from_address("10.0.0.2") == 200


async def test_and_a_hundred_a_day(visitor, model, redis, monkeypatch):
    model.script = [final("ask")]
    monkeypatch.setattr(service, "MESSAGES_PER_DAY", 2)
    assert [(await send(visitor, "hi")).status_code for _ in range(3)] == [200, 200, 429]
    (key,) = [key async for key in redis.scan_iter("agent:day:*")]
    assert 0 < await redis.ttl(key) <= service.DAY_S


async def test_without_redis_the_agent_still_answers(visitor, monkeypatch):
    monkeypatch.setattr(service.app.state, "redis", redis_away())
    assert (await send(visitor)).status_code == 200


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"message": ""},
        {"message": "   "},
        {"message": 5},
        {"message": "x" * 1001},
        {"message": "hi", "session": ""},
        {"message": "hi", "session": "a b"},
        {"message": "hi", "session": "é"},
        {"message": "hi", "session": "x\r\nAuthorization: y"},
        {"message": "hi", "session": "x" * 65},
    ],
)
async def test_a_bad_message_is_refused_before_it_costs_anything(visitor, model, body):
    response = await visitor.post("/api/chat", json=body)
    assert code_of(response) == (400, "invalid_request")
    assert model.requests == []


async def test_a_chat_ends_after_twenty_messages(visitor, model, monkeypatch):
    model.script = [final("ask")]
    monkeypatch.setattr(service, "MAX_TURNS", 2)
    codes = [(await send(visitor, "hi", session="long")).status_code for _ in range(3)]
    assert codes == [200, 200, 400]
    assert (await send(visitor, "hi", session="other")).status_code == 200


async def test_one_message_at_a_time_in_a_chat(visitor, model):
    model.script = [final("ask")]
    play = model.stream

    async def slow(req):
        await asyncio.sleep(0.2)
        async for chunk in play(req):
            yield chunk

    model.stream = slow
    answers = await asyncio.gather(*(send(visitor, "hi", session="same") for _ in range(3)))
    assert sorted(answer.status_code for answer in answers) == [200, 429, 429]
    assert (await send(visitor, "hi", session="same")).status_code == 200


async def test_who_hangs_up_can_come_back(visitor, model):
    """The page closes in the middle of an answer. The chat must not stay busy for ever."""
    chat = service.app.state.chats.get("gone")
    events = service.as_sse(service.answer(service.app.state.agent, chat, MY_NUMBER))
    reader = asyncio.create_task(anext(events))
    assert '"message"' in await reader
    assert chat.busy
    await events.aclose()
    del events
    await asyncio.sleep(0.05)
    assert not chat.busy


async def test_the_oldest_chat_is_forgotten_with_its_refunds(visitor, model, monkeypatch):
    monkeypatch.setattr(service, "MAX_SESSIONS", 2)
    orders = service.app.state.chats._orders
    await send(visitor, session="first")
    count = "SELECT count(*) FROM refunds WHERE session = 'first'"
    assert orders._db.execute(count).fetchone()[0] == 1
    model.script = [final("ask")]
    await send(visitor, "hi", session="second")
    await send(visitor, "hi", session="first")  # used again, so the second one is the oldest
    await send(visitor, "hi", session="third")
    assert orders._db.execute(count).fetchone()[0] == 1
    await send(visitor, "hi", session="fourth")
    assert orders._db.execute(count).fetchone()[0] == 0
    assert list(service.app.state.chats._sessions) == ["third", "fourth"]


# ---------------------------------------------------------------- the page


async def test_the_page_needs_nothing_from_elsewhere(visitor):
    page = await visitor.get("/")
    assert page.headers["content-security-policy"].startswith("default-src 'self'")
    files = re.findall(r'(?:src|href)="([^"]+)"', page.text)
    assert set(files) == {"static/icon.svg", "static/agent.css", "static/agent.js"}
    texts = [page.text]
    for name in set(files):
        answer = (await visitor.get(f"/{name}")).raise_for_status()
        texts.append(answer.text)
    for text in texts:
        assert not re.findall(r"https?://(?!www\.w3\.org/2000/svg)", text)
        # Everything goes in as text. One of these would turn a customer's words into HTML.
        for danger in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
            assert danger not in text
    assert "invented" in page.text
    assert " onclick=" not in page.text and "<style" not in page.text


async def test_the_examples_are_on_offer(visitor):
    assert len(service.EXAMPLES) == 8
    assert all(
        example["label"] and "My number is" in example["message"] for example in service.EXAMPLES
    )
    page = html.unescape((await visitor.get("/")).text)
    assert all(
        f'title="{example["message"]}">{example["label"]}<' in page for example in service.EXAMPLES
    )


def test_the_address_is_the_one_that_caddy_saw():
    class Request:
        headers = {"x-forwarded-for": "6.6.6.6, 10.0.0.9"}

    assert address_of(Request) == "10.0.0.9"
