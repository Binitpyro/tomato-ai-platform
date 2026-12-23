"""Partitions of the traces table, and budgets after Redis lost its data (R19, R20)."""

import asyncio
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from decimal import Decimal

import asyncpg
import pytest

from common.config import IST, Settings
from common.db import PARTITION_DAYS_AHEAD, create_pool, prepare_database
from common.trace import TraceEvent, new_trace
from gateway.budgets import KEEP_COUNTERS_S, counters, settle
from trace_worker import housekeeping
from trace_worker.housekeeping import (
    KEEP_DAYS,
    delete_old_experiments,
    restore_budgets,
    tidy_partitions,
)

pytestmark = pytest.mark.integration

NOW = datetime.now(IST)
MONTH_START = NOW.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


@pytest.fixture
async def pool(empty_db_settings: Settings) -> AsyncIterator[asyncpg.Pool]:
    await prepare_database(empty_db_settings)
    async with await create_pool(empty_db_settings.database_url) as pool:
        yield pool


async def partitions(pool: asyncpg.Pool) -> set[str]:
    rows = await pool.fetch(
        "SELECT inhrelid::regclass::text FROM pg_inherits WHERE inhparent = 'traces'::regclass"
    )
    return {row[0] for row in rows}


def named(first: int, last: int) -> set[str]:
    return {f"traces_{NOW + timedelta(days=ahead):%Y%m%d}" for ahead in range(first, last + 1)}


async def add_trace(pool: asyncpg.Pool, started_at: datetime, team: int | None, cost: str) -> None:
    await pool.execute("SELECT create_trace_partition($1)", started_at.astimezone(IST).date())
    await pool.execute(
        "INSERT INTO traces (trace_id, started_at, team_id, cost_inr, tokens_in, tokens_out,"
        " latency_ms, status) VALUES (gen_random_uuid()::text, $1, $2, $3, 10, 5, 1, 'ok')",
        started_at,
        team,
        Decimal(cost),
    )


async def spent(redis, team: int) -> list[str | None]:
    """Money and tokens of the team this month, and money of all teams today."""
    return await redis.mget(counters(TraceEvent("", NOW, team_id=team)))


# --- Partitions -------------------------------------------------------------------------------


async def test_old_partitions_go_and_the_coming_days_stay(pool):
    assert KEEP_DAYS == 35, "the budgets of a month need all of its traces"
    for age in (KEEP_DAYS, KEEP_DAYS + 1, 400):
        day = (NOW - timedelta(days=age)).date()
        await pool.execute("SELECT create_trace_partition($1)", day)
    missing = f"traces_{NOW + timedelta(days=PARTITION_DAYS_AHEAD):%Y%m%d}"
    await pool.execute(f"DROP TABLE {missing}")

    await asyncio.gather(*[tidy_partitions(pool) for _ in range(4)])  # like several workers

    expected = named(0, PARTITION_DAYS_AHEAD) | named(-KEEP_DAYS, -KEEP_DAYS)
    assert await partitions(pool) == expected


async def test_old_votes_and_shadow_results_go(pool):
    team = await pool.fetchval("INSERT INTO teams (name) VALUES ('a') RETURNING id")
    for age in (KEEP_DAYS - 1, KEEP_DAYS + 1):
        await pool.execute(
            "INSERT INTO feedback (team_id, trace_id, score, created_at)"
            " VALUES ($1, $2, 1, now() - make_interval(days => $3))",
            *(team, f"{age} days", age),
        )
        await pool.execute(
            "INSERT INTO shadow_results (trace_id, team_id, route, candidate_model, latency_ms,"
            " cost_inr, live_model, live_latency_ms, live_cost_inr, created_at)"
            " VALUES ($2, $1, 'r', 'm', 1, 0, 'n', 1, 0, now() - make_interval(days => $3))",
            *(team, f"{age} days", age),
        )

    await delete_old_experiments(pool)

    for table in ("feedback", "shadow_results"):
        rows = await pool.fetch(f"SELECT trace_id FROM {table}")
        assert [row[0] for row in rows] == [f"{KEEP_DAYS - 1} days"], table


async def test_workers_that_tidy_at_once_do_not_disturb_each_other(pool):
    async def tidy(delay_s: float) -> None:
        await asyncio.sleep(delay_s)  # so that some look at the list while others drop
        await tidy_partitions(pool)

    for _ in range(5):
        for age in range(KEEP_DAYS + 5, KEEP_DAYS + 25):
            await pool.execute(
                "SELECT create_trace_partition($1)", (NOW - timedelta(days=age)).date()
            )
        await asyncio.gather(*(tidy(number * 0.004) for number in range(10)))


async def test_dropping_gives_way_to_a_long_query(pool):
    old = NOW - timedelta(days=60)
    await add_trace(pool, old, 1, "1")
    async with pool.acquire() as reader, reader.transaction():
        await reader.fetch("SELECT count(*) FROM traces")
        with pytest.raises(asyncpg.LockNotAvailableError):
            await tidy_partitions(pool)
    await tidy_partitions(pool)
    assert f"traces_{old:%Y%m%d}" not in await partitions(pool)


# --- Budgets ----------------------------------------------------------------------------------


async def test_missing_counters_come_back_from_the_traces(pool, redis):
    await add_trace(pool, NOW, 1, "1.25")
    await add_trace(pool, NOW, 1, "0.000001")
    await add_trace(pool, NOW, 2, "3")
    await add_trace(pool, NOW, None, "7")  # no team, so no budget
    await add_trace(pool, MONTH_START - timedelta(seconds=1), 1, "100")  # last month

    await restore_budgets(redis, pool)

    assert await spent(redis, 1) == ["1250001", "30", "4250001"]
    assert await spent(redis, 2) == ["3000000", "15", "4250001"]
    for key in counters(TraceEvent("", NOW, team_id=1)):
        assert KEEP_COUNTERS_S - 60 < await redis.ttl(key) <= KEEP_COUNTERS_S


async def test_a_day_starts_at_midnight_in_india(pool, redis):
    if NOW.day == 1:
        pytest.skip("yesterday belongs to another month")
    midnight = NOW.replace(hour=0, minute=0, second=0, microsecond=0)
    await add_trace(pool, midnight - timedelta(seconds=1), 1, "1")
    await add_trace(pool, midnight, 1, "2")
    await restore_budgets(redis, pool)
    assert await spent(redis, 1) == ["3000000", "30", "2000000"]


async def test_a_new_charge_does_not_hide_the_lost_month(pool, redis):
    """Redis is empty, and a request is charged before anybody has noticed."""
    await add_trace(pool, NOW, 1, "40")
    charged = new_trace(team_id=1, cost_inr=Decimal("0.5"), tokens_in=1, tokens_out=1)
    await settle(redis, charged)
    await restore_budgets(redis, pool)
    assert (await spent(redis, 1))[0] == "40000000"  # 0.5 too low until its trace has arrived

    await add_trace(pool, NOW, 1, "0.5")
    await redis.delete(housekeeping.BUDGETS_CHECKED)
    await restore_budgets(redis, pool)
    assert (await spent(redis, 1))[0] == "40500000"


async def test_a_counter_is_never_lowered(pool, redis):
    """Charges are always ahead of their traces."""
    await add_trace(pool, NOW, 1, "1")
    spend, tokens, today = counters(TraceEvent("", NOW, team_id=1))
    await redis.mset({spend: 9_000_000, tokens: 900, today: 9_500_000})
    await restore_budgets(redis, pool)
    assert await spent(redis, 1) == ["9000000", "900", "9500000"]


async def test_the_check_runs_at_once_after_a_loss_and_rarely_otherwise(pool, redis):
    await add_trace(pool, NOW, 1, "1")
    await restore_budgets(redis, pool)
    spend = counters(TraceEvent("", NOW, team_id=1))[0]
    await redis.delete(spend)
    await restore_budgets(redis, pool)
    assert await redis.get(spend) is None  # not yet: checked a moment ago
    await redis.flushdb()
    await restore_budgets(redis, pool)
    assert await redis.get(spend) == "1000000"


async def test_a_failure_does_not_end_the_housekeeping():
    calls = 0

    async def work() -> None:
        nonlocal calls
        calls += 1
        raise ConnectionRefusedError

    task = asyncio.create_task(housekeeping.every(0, work))
    await asyncio.sleep(0.05)
    task.cancel()
    assert calls > 1
