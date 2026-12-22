"""From the queue of the gateway through Redis into Postgres: every trace arrives, and once."""

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from decimal import Decimal

import asyncpg
import pytest
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import OutOfMemoryError

from common.config import IST, Settings
from common.db import create_pool, prepare_database
from common.trace import (
    TRACE_GROUP,
    TRACE_STREAM,
    Attempt,
    TraceEvent,
    TraceQueue,
    dropped_key,
    new_trace,
)
from gateway import flusher
from gateway.flusher import Flusher
from trace_worker import writer
from trace_worker.writer import Writer

pytestmark = pytest.mark.integration


@pytest.fixture
async def pool(empty_db_settings: Settings) -> AsyncIterator[asyncpg.Pool]:
    await prepare_database(empty_db_settings)
    async with await create_pool(empty_db_settings.database_url) as pool:
        yield pool


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch) -> None:
    monkeypatch.setattr(flusher, "PAUSE_S", 0.01)
    monkeypatch.setattr(flusher, "RETRY_S", 0.01)
    monkeypatch.setattr(flusher, "LAST_REQUESTS_S", 0)
    monkeypatch.setattr(writer, "PAUSE_S", 0.01)


async def append(redis: Redis, *events: TraceEvent | str) -> None:
    for event in events:
        text = event if isinstance(event, str) else event.to_json()
        await redis.xadd(TRACE_STREAM, {"event": text})


async def drain(worker: Writer) -> None:
    """Step until nothing is left. The first step may only create the group."""
    for _ in range(3):
        while await worker.step():
            pass


async def stored(pool: asyncpg.Pool) -> list[str]:
    return [row[0] for row in await pool.fetch("SELECT trace_id FROM traces ORDER BY started_at")]


async def waiting(redis: Redis) -> tuple[int, int]:
    """Entries in the stream, and those that a worker took and did not finish."""
    pending = await redis.xpending(TRACE_STREAM, TRACE_GROUP)
    return await redis.xlen(TRACE_STREAM), pending["pending"]


async def until(condition, seconds: float = 5) -> None:
    async with asyncio.timeout(seconds):
        while not await condition():  # noqa: ASYNC110
            await asyncio.sleep(0.01)


# --- Trace worker -----------------------------------------------------------------------------


async def test_every_field_arrives_in_its_column(pool, redis):
    event = new_trace(
        session_id="s-1", team_id=1, key_id=2, route="refunds", requested_model="auto",
        provider="gemini", model="gemini/x", fallback=True, cache_hit=True, prompt_version="p@2",
        attempts=[Attempt("groq", "groq/a", "timeout", 12.5), Attempt("gemini", "x", "ok", 9)],
        tokens_in=10, tokens_out=20, usage_estimated=True, cost_inr=Decimal("0.000123"),
        saved_inr=Decimal("1.5"), latency_ms=30.5, ttfb_ms=11.0, overhead_ms=2.5, status="partial",
        http_status=200, error_code="provider_unavailable", repair_attempted=True,
        redacted_preview="call [PHONE_1] नमस्ते",
    )  # fmt: skip
    await append(redis, event)
    await drain(Writer(redis, pool))

    row = dict(await pool.fetchrow("SELECT * FROM traces"))
    row["attempts"] = [Attempt(**attempt) for attempt in row["attempts"]]
    assert TraceEvent(**row) == event


async def test_the_same_event_twice_is_one_row(pool, redis):
    event = new_trace()
    await append(redis, event, event)
    await drain(Writer(redis, pool))
    await append(redis, event)
    await drain(Writer(redis, pool))
    assert await stored(pool) == [event.trace_id]
    assert await waiting(redis) == (0, 0)
    assert await redis.get(dropped_key()) is None, "a copy is not a lost event"


@pytest.mark.parametrize("killed_after", ["_take", "_store"])
async def test_a_killed_worker_loses_and_repeats_nothing(pool, redis, monkeypatch, killed_after):
    """_take: before anything was stored. _store: after the commit, before Redis heard of it."""
    events = [new_trace() for _ in range(20)]
    await append(redis, *events)

    class Killed(BaseException):
        pass

    dying = Writer(redis, pool)
    await dying.step()  # creates the group
    work = getattr(dying, killed_after)

    async def die(*args):
        await work(*args)
        raise Killed

    monkeypatch.setattr(dying, killed_after, die)
    with pytest.raises(Killed):
        await dying.step()
    assert await waiting(redis) == (20, 20)

    successor = Writer(redis, pool)
    assert await successor.step() == 0, "it took over what another worker may still be doing"
    monkeypatch.setattr(writer, "ABANDONED_MS", 0)
    await drain(successor)
    assert sorted(await stored(pool)) == sorted(event.trace_id for event in events)
    assert await waiting(redis) == (0, 0)


BAD = {
    "a status that the table forbids": {"status": "nonsense"},
    "text where a number belongs": {"latency_ms": "fast"},
    "a number that is too big": {"tokens_in": 10**12},
    "no trace id": {"trace_id": None},
    "a day without a partition": {"started_at": "2020-01-01T00:00:00+05:30"},
    "no time at all": {"started_at": None},
    "NaN": {"attempts": [float("nan")]},
}


@pytest.mark.parametrize("change", BAD.values(), ids=BAD)
async def test_one_bad_row_does_not_cost_the_others(pool, redis, caplog, change):
    events = [new_trace(redacted_preview="secret words") for _ in range(100)]
    bad = json.dumps(json.loads(events[50].to_json()) | change)
    await append(redis, *events[:50], bad, *events[51:])
    await drain(Writer(redis, pool))
    assert len(await stored(pool)) == 99
    assert await waiting(redis) == (0, 0)
    assert await redis.get(dropped_key()) == "1"
    assert "Skipped 1 traces" in caplog.text and "secret words" not in caplog.text


@pytest.mark.parametrize("text", ["not json", "[1, 2]", "null", '"text"', "[" * 100_000])
async def test_an_entry_that_is_no_event_is_skipped(pool, redis, text):
    good = new_trace()
    await append(redis, text, good)
    await redis.xadd(TRACE_STREAM, {"other": "field"})
    await drain(Writer(redis, pool))
    assert await stored(pool) == [good.trace_id]
    assert await waiting(redis) == (0, 0)
    assert await redis.get(dropped_key()) == "2"


async def test_text_that_postgres_or_utf8_cannot_hold_does_not_cost_the_row(pool, redis):
    """A caller chooses the model name, so this is in anybody's hands."""
    queue = TraceQueue()
    queue.emit(new_trace(requested_model="zero\0byte"))
    queue.emit(new_trace(requested_model="half \ud83d emoji"))
    await Flusher(redis, queue).finish()
    await drain(Writer(redis, pool))
    names = await pool.fetch("SELECT requested_model FROM traces ORDER BY started_at")
    assert [name[0] for name in names] == ["zerobyte", "half ? emoji"]


async def test_gateway_and_worker_may_have_different_versions(pool, redis):
    newer, older = json.loads(new_trace().to_json()), json.loads(new_trace().to_json())
    newer["field_of_tomorrow"] = 1
    del older["attempts"], older["saved_inr"]
    await append(redis, json.dumps(newer), json.dumps(older))
    await drain(Writer(redis, pool))
    assert await stored(pool) == [newer["trace_id"], older["trace_id"]]


async def test_an_event_older_than_the_database_gets_its_partition(pool, redis):
    event = TraceEvent("old", datetime.now(IST) - timedelta(days=3))
    await append(redis, event)
    await drain(Writer(redis, pool))
    assert await stored(pool) == ["old"]


async def test_postgres_away_and_back(pool, redis, monkeypatch):
    before, during = new_trace(), new_trace()
    away = True

    class Database:
        async def execute(self, *args):
            if away:
                raise ConnectionRefusedError
            return await pool.execute(*args)

    await append(redis, before)
    task = asyncio.create_task(writer.write_traces(redis, Database()))
    try:
        await asyncio.sleep(0.2)
        await append(redis, during)
        assert await stored(pool) == [] and (await waiting(redis))[0] == 2
        away = False

        async def both() -> bool:
            return await stored(pool) == [before.trace_id, during.trace_id]

        await until(both)
    finally:
        task.cancel()


async def test_a_database_error_that_is_not_the_rows_fault_keeps_the_row(pool, redis):
    class FullDisk:
        async def execute(self, *_args):
            raise asyncpg.DiskFullError("no space")

    await append(redis, new_trace())
    worker = Writer(redis, FullDisk())
    await worker.step()
    with pytest.raises(asyncpg.DiskFullError):
        await worker.step()
    assert await redis.get(dropped_key()) is None
    assert await waiting(redis) == (1, 1)


async def test_a_flushed_redis_gets_its_stream_and_group_again(pool, redis):
    worker = Writer(redis, pool)
    await append(redis, new_trace())
    await drain(worker)
    await redis.flushdb()
    await append(redis, new_trace())
    await drain(worker)
    assert len(await stored(pool)) == 2


async def test_two_workers_share_the_work(pool, redis):
    events = [new_trace() for _ in range(1200)]
    async with redis.pipeline() as pipe:
        for event in events:
            pipe.xadd(TRACE_STREAM, {"event": event.to_json()})
        await pipe.execute()
    first, second = Writer(redis, pool), Writer(redis, pool)
    await first.step()
    assert await asyncio.gather(first.step(), second.step()) == [500, 500]
    await drain(first)
    assert len(await stored(pool)) == 1200


# --- Flusher ----------------------------------------------------------------------------------


async def test_the_flusher_survives_a_redis_that_goes_away(redis, monkeypatch):
    queue = TraceQueue(max_events=5)
    connect = redis.pipeline

    def away(**_options):
        raise RedisConnectionError

    monkeypatch.setattr(redis, "pipeline", away)
    task = asyncio.create_task(Flusher(redis, queue).run())
    try:
        queue.emit(new_trace(route="0"))
        await asyncio.sleep(0.1)  # the flusher holds this one, so the queue has room for five
        for number in range(1, 9):
            queue.emit(new_trace(route=str(number)))
        monkeypatch.setattr(redis, "pipeline", connect)

        async def empty() -> bool:
            return await redis.xlen(TRACE_STREAM) == 6

        await until(empty)
    finally:
        task.cancel()
    entries = await redis.xrange(TRACE_STREAM)
    routes = [json.loads(fields["event"])["route"] for _, fields in entries]
    assert routes == ["0", "1", "2", "3", "4", "5"]
    assert await redis.get(dropped_key()) == "3"


async def test_a_full_redis_gets_the_batch_later(redis, monkeypatch):
    async def full(*_args, **_options):
        raise OutOfMemoryError("command not allowed when used memory > 'maxmemory'")

    queue = TraceQueue()
    for _ in range(3):
        queue.emit(new_trace())
    sender = Flusher(redis, queue)
    with monkeypatch.context() as patch:
        patch.setattr("redis.asyncio.client.Pipeline.execute", full)
        await sender.finish()
    await sender.finish()
    assert await redis.xlen(TRACE_STREAM) == 3


async def test_the_stream_cannot_fill_redis_and_what_it_loses_is_counted(redis, monkeypatch):
    monkeypatch.setattr(flusher, "STREAM_LENGTH", 100)
    queue = TraceQueue()
    for _ in range(1000):
        queue.emit(new_trace())
    sender = Flusher(redis, queue)
    await sender.finish()
    queue.emit(new_trace())  # what the last batch pushed out is reported with the next one
    await sender.finish()
    left, lost = await redis.xlen(TRACE_STREAM), int(await redis.get(dropped_key()))
    assert left < 300, "Redis trims whole nodes of 100 entries"
    assert left + lost + sender._trimmed == 1001


async def test_the_last_events_are_sent_when_the_gateway_stops(redis, monkeypatch):
    queue = TraceQueue()
    monkeypatch.setattr(flusher, "PAUSE_S", 60)  # the running flusher is of no help here
    async with flusher.flushing(redis, queue):
        queue.emit(new_trace())
        await asyncio.sleep(0.1)
        for _ in range(120):
            queue.emit(new_trace())
    assert await redis.xlen(TRACE_STREAM) == 121


async def test_stopping_does_not_wait_for_a_missing_redis(redis, monkeypatch):
    monkeypatch.setattr(flusher, "LAST_SEND_S", 0.2)

    async def hang(*_args, **_options):
        await asyncio.sleep(60)

    monkeypatch.setattr("redis.asyncio.client.Pipeline.execute", hang)
    queue = TraceQueue()
    queue.emit(new_trace())
    async with asyncio.timeout(1):
        await Flusher(redis, queue).finish()
