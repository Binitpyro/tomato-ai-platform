"""How the hot path talks to Redis."""

import asyncio
import time

import pytest
from redis.asyncio import Redis

import common.db
from common.db import create_redis, redis_or_none
from common.errors import GatewayError
from gateway.limits import count_request
from tests.integration.conftest import REDIS_URL

pytestmark = pytest.mark.integration


async def test_the_answer_or_none(redis, monkeypatch):
    assert await redis_or_none(redis.incr("a")) == 1
    assert await redis_or_none(redis.lpush("a", "b")) is None  # "a" holds a number

    monkeypatch.setattr(common.db, "REDIS_TIMEOUT_S", 0.1)
    assert await redis_or_none(redis.blpop("never", timeout=5)) is None  # too slow
    assert await redis_or_none(redis.incr("a")) is None  # nobody waits for it again so soon
    assert await redis_or_none(redis.incr("a"), always_ask=True) == 2
    monkeypatch.setattr(common.db, "redis_back_at", 0.0)
    assert await redis_or_none(redis.incr("a")) == 3  # and the client still works


async def test_no_redis_at_all_does_not_hold_a_request_up(monkeypatch):
    """The client itself would try for many seconds."""
    monkeypatch.setattr(common.db, "REDIS_TIMEOUT_S", 0.3)

    async def never_answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.read()  # until the client hangs up
        writer.close()

    async with await asyncio.start_server(never_answer, "127.0.0.1", 0) as silent:
        port = silent.sockets[0].getsockname()[1]
        async with Redis(host="127.0.0.1", port=port) as client:
            started = time.perf_counter()
            assert await redis_or_none(client.ping()) is None
            assert time.perf_counter() - started < 1


async def test_a_delay_of_our_own_is_not_a_missing_redis(redis, monkeypatch):
    """A 2 MB body blocks the worker for a second. That must not switch the limits off."""
    monkeypatch.setattr(common.db, "REDIS_TIMEOUT_S", 0.5)
    work = [asyncio.create_task(redis_or_none(redis.incr("a"))) for _ in range(5)]
    await asyncio.sleep(0)
    time.sleep(0.7)  # noqa: ASYNC251 - that is the point
    assert sorted(await asyncio.gather(*work)) == [1, 2, 3, 4, 5]
    assert common.db.redis_back_at == 0


async def test_more_requests_than_connections_keep_their_limit(redis):
    """The usual pool raised an error at 100, and all limits were off for two seconds."""
    async with create_redis(REDIS_URL) as client:

        async def accepted() -> bool:
            try:
                await count_request(client, "rl:many", 5, "")
            except GatewayError:
                return False
            return True

        outcomes = await asyncio.gather(*(accepted() for _ in range(400)))
        assert sum(outcomes) == 5
        await client.delete("rl:many")
