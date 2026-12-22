"""Postgres: the connection pool and the migration runner. And time limits for both stores."""

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import asyncpg
from redis.asyncio import BlockingConnectionPool, Redis
from redis.exceptions import RedisError, ResponseError

from common.config import REPO_ROOT, Settings
from common.pricing import read_catalog, sync_catalog

log = logging.getLogger(__name__)

MIGRATIONS_DIR = REPO_ROOT / "migrations"

# Any fixed number works, as long as every service uses the same one.
MIGRATION_LOCK_ID = 20261222

# Trace partitions are created this many days ahead, so midnight never finds one missing.
PARTITION_DAYS_AHEAD = 7

# Redis answers within a millisecond. This is for the day when it does not.
REDIS_TIMEOUT_S = 1
# After a failure nobody asks for this long. Four steps before each provider call use Redis, and
# every one of them would wait for the time limit.
REDIS_PAUSE_S = 2
redis_back_at = 0.0  # on the clock of time.monotonic()


async def create_pool(database_url: str) -> asyncpg.Pool:
    return await asyncpg.create_pool(database_url, min_size=1, max_size=10, init=_use_json)


async def _use_json(conn: asyncpg.Connection) -> None:
    """Read and write jsonb columns as Python objects instead of strings."""
    await conn.set_type_codec("jsonb", schema="pg_catalog", encoder=json.dumps, decoder=json.loads)


async def give_up_after[T](seconds: float, query: Coroutine[Any, Any, T]) -> T:
    """The result of a query, or a TimeoutError when the database hangs.

    A plain timeout does not help there: asyncpg waits until a cancelled query has really ended.
    shield() leaves the query behind instead.
    """
    return await asyncio.wait_for(asyncio.shield(query), seconds)


def create_redis(url: str) -> Redis:
    """At most 50 connections, and whoever comes next waits for one. The usual pool raises an error
    at 100 instead, which looks like a missing Redis and would switch all limits off."""
    return Redis.from_pool(BlockingConnectionPool.from_url(url, decode_responses=True))


@asynccontextmanager
async def redis_time_limit() -> AsyncIterator[None]:
    """REDIS_TIMEOUT_S, but a delay of our own does not count as a slow Redis.

    Checking a 2 MB body blocks everything for about a second, while the answer of Redis is already
    here. So the time is counted in five steps, and a delay uses up one of them, however long it is.
    """
    loop = asyncio.get_running_loop()
    step_s = REDIS_TIMEOUT_S / 5
    async with asyncio.timeout(None) as limit:

        def step(left: int) -> None:
            nonlocal timer
            if left:
                timer = loop.call_later(step_s, step, left - 1)
            else:
                limit.reschedule(loop.time())  # now

        timer = loop.call_later(step_s, step, 4)
        try:
            yield
        finally:
            timer.cancel()


async def redis_or_none[T](work: Coroutine[Any, Any, T], always_ask: bool = False) -> T | None:
    """What Redis answers, or None when it is away, full or slow. The request then goes on without.

    Limits, breakers and quotas protect the platform, so they must not be what stops it.
    `always_ask` is for work after the last byte, which delays nobody.
    """
    global redis_back_at
    if time.monotonic() < redis_back_at and not always_ask:
        work.close()  # or Python warns that it was never awaited
        return None
    try:
        async with redis_time_limit():
            return await work
    except (RedisError, OSError) as exc:  # a timeout is an OSError
        log.error("Going on without Redis: %s", type(exc).__name__)
        if not isinstance(exc, ResponseError):  # that one is an answer, so Redis is there
            redis_back_at = time.monotonic() + REDIS_PAUSE_S
        return None


async def prepare_database(settings: Settings) -> None:
    """Bring the database up to date. Every service calls this at start."""
    conn = await asyncpg.connect(settings.database_url)
    try:
        # Several services start at once; the first takes the lock and the rest wait here.
        await conn.execute("SELECT pg_advisory_lock($1)", MIGRATION_LOCK_ID)
        await run_migrations(conn, load_migrations())
        await conn.execute("SELECT ensure_trace_partitions($1)", PARTITION_DAYS_AHEAD)
        await sync_catalog(conn, read_catalog(settings.model_catalog_path, settings.fx_inr_per_usd))
        await _enable_readonly_login(conn, settings.readonly_db_password.get_secret_value())
    finally:
        await conn.close()  # closing the session also releases the lock


def load_migrations(folder: Path = MIGRATIONS_DIR) -> list[tuple[str, str]]:
    """Return (file name, SQL) pairs in name order: 001_..., 002_..."""
    return [(path.name, path.read_text(encoding="utf-8")) for path in sorted(folder.glob("*.sql"))]


async def run_migrations(conn: asyncpg.Connection, migrations: list[tuple[str, str]]) -> list[str]:
    """Apply the migrations that have not run yet and return their names."""
    await conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations"
        " (name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
    )
    done = {row["name"] for row in await conn.fetch("SELECT name FROM schema_migrations")}
    applied = []
    for name, sql in migrations:
        if name in done:
            continue
        # One transaction per file: a failed migration leaves nothing half-done.
        async with conn.transaction():
            await conn.execute(sql)
            await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1)", name)
        applied.append(name)
    return applied


async def _enable_readonly_login(conn: asyncpg.Connection, password: str) -> None:
    """Give the read-only role a password, which is what lets it log in.

    Blanking the password later does not lock the role again. That takes
    `ALTER ROLE tomato_readonly NOLOGIN` by hand: the role is shared by every database on the
    server, so an automatic lock would let a test run lock out a running stack.
    """
    if not password:
        return
    # ALTER ROLE takes no bind parameters, so let Postgres quote the value itself (%L).
    statement = await conn.fetchval(
        "SELECT format('ALTER ROLE tomato_readonly LOGIN PASSWORD %L', $1::text)", password
    )
    await conn.execute(statement)
