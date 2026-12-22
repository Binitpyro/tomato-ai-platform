"""Requests per minute, counted by a real Redis."""

import asyncio
import json
from collections import Counter

import httpx
import pytest

from common.errors import GatewayError
from gateway import hooks, limits
from gateway.limits import count_request
from tests.unit.test_gateway_fakes import (
    AUTH,
    HELLO,
    KEY_ROW,
    WORKS,
    FakeAdapter,
    make_app,
    make_router,
)

pytestmark = pytest.mark.integration


async def accepted(redis, limit: int, key: str = "rl:1") -> bool:
    try:
        await count_request(redis, key, limit, "")
    except GatewayError as error:
        assert error.code == "rate_limit_exceeded"
        assert 1 <= int(error.headers["retry-after"]) <= 60
        return False
    return True


async def test_parallel_requests_get_exactly_the_limit(redis):
    outcomes = Counter(await asyncio.gather(*(accepted(redis, 5) for _ in range(50))))
    assert outcomes == {True: 5, False: 45}
    assert await redis.zcard("rl:1") == 5  # the refused ones were not counted
    assert await accepted(redis, 5, "rl:2")  # another key has a limit of its own


async def test_the_window_slides(redis, monkeypatch):
    """A fixed window would give all three back at once."""
    monkeypatch.setattr(limits, "WINDOW_S", 1)
    assert await accepted(redis, 3) and await accepted(redis, 3)
    await asyncio.sleep(0.6)
    assert await accepted(redis, 3)
    assert not await accepted(redis, 3)
    await asyncio.sleep(0.5)  # the first two have left the window
    assert [await accepted(redis, 3) for _ in range(3)] == [True, True, False]
    await asyncio.sleep(1.1)
    assert await redis.keys() == []


@pytest.mark.parametrize(("limit", "expected"), [(0, False), (2**31 - 1, True)])
async def test_the_smallest_and_the_largest_limit(redis, limit, expected):
    assert await accepted(redis, limit) is expected
    if not expected:
        with pytest.raises(GatewayError) as caught:
            await count_request(redis, "rl:1", limit, "")
        assert caught.value.headers["retry-after"] == "60"


async def test_a_lowered_limit_waits_for_enough_requests_to_leave(redis):
    for _ in range(3):
        assert await accepted(redis, 3)
    # Seconds 10, 20 and 30 of the window instead of now.
    now = (await redis.time())[0] * 1000
    for age_s, name in zip((30, 20, 10), await redis.zrange("rl:1", 0, -1), strict=True):
        await redis.zadd("rl:1", {name: now - age_s * 1000})
    waits = []
    for limit in (3, 1):
        with pytest.raises(GatewayError) as caught:
            await count_request(redis, "rl:1", limit, "")
        waits.append(int(caught.value.headers["retry-after"]))
    assert waits == pytest.approx([30, 50], abs=2)


@pytest.fixture
async def client(redis):
    app = make_app(make_router(FakeAdapter("groq", *WORKS)), redis=redis)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


async def test_every_answer_says_what_is_left(client):
    """KEY_ROW allows 60 a minute."""
    left = []
    for body in ({}, {"stream": True}, {"temperature": "hot"}):
        response = await client.post(
            "/v1/chat/completions", json={"messages": HELLO, **body}, headers=AUTH
        )
        assert response.headers["x-ratelimit-limit-requests"] == str(KEY_ROW["rpm"])
        left.append(response.headers["x-ratelimit-remaining-requests"])
    assert response.status_code == 400  # a bad body counts too
    assert left == ["59", "58", "57"]


async def test_the_limit_comes_after_the_key_and_before_the_body(client, monkeypatch):
    monkeypatch.setitem(KEY_ROW, "rpm", 1)
    ask = {"url": "/v1/chat/completions", "content": "{broken"}
    statuses = [(await client.post(**ask, headers=AUTH)).status_code for _ in range(2)]
    assert statuses == [400, 429]
    assert (await client.post(**ask)).status_code == 401
    assert (await client.get("/v1/models", headers=AUTH)).status_code == 200  # not limited


async def test_new_teams_are_limited_per_address(client, monkeypatch):
    monkeypatch.setattr(hooks, "MAX_TEAMS_PER_MINUTE", 2)

    async def create(forwarded: str | None) -> int:
        headers = {"x-forwarded-for": forwarded} if forwarded else {}
        response = await client.post("/api/eval/team", content=json.dumps({}), headers=headers)
        if response.status_code == 429:
            assert response.json()["error"]["code"] == "rate_limit_exceeded"
            assert "2 teams per minute" in response.json()["error"]["message"]
        return response.status_code

    # Caddy adds the last address. Those before it are what the caller claims.
    assert [await create(f"10.0.0.{n}, 203.0.113.9") for n in range(3)] == [200, 200, 429]
    assert await create("203.0.113.10") == 200
    assert await create(None) == 200  # without Caddy, the address of the connection
