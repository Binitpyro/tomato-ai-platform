"""What has to be done now and then: partitions for the coming days, old rows, and budgets after a
loss.

Two workers may do all of this at the same time.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

import asyncpg
from redis.asyncio import Redis

from common.config import IST
from common.db import PARTITION_DAYS_AHEAD
from common.trace import TraceEvent
from gateway.budgets import KEEP_COUNTERS_S, counters, micro

log = logging.getLogger(__name__)

# More than a month, because restore_budgets() adds up the traces of a whole month.
KEEP_DAYS = 35
# Once a day would do. Every hour, a run that failed is soon made up for, and midnight in India
# needs no special care, because the coming days are always there already.
PARTITIONS_EVERY_S = 3600
EXPIRED_EVERY_S = 3600

# Its absence means that Redis lost its data, or that the last check was ten minutes ago.
BUDGETS_CHECKED = "budgets:checked"
CHECK_BUDGETS_EVERY_S = 600
LOOK_EVERY_S = 1

SPENT = """
SELECT team_id, sum(cost_inr) AS month, sum(tokens_in + tokens_out) AS tokens,
       coalesce(sum(cost_inr) FILTER (WHERE started_at >= $2), 0) AS today
FROM traces WHERE started_at >= $1 AND team_id IS NOT NULL
GROUP BY team_id
"""

# KEYS: counters. ARGV: how long to keep them, then the least that each of them must show.
# Returns how many were too low.
RAISE = """
local raised = 0
for i, key in ipairs(KEYS) do
    if tonumber(redis.call('GET', key) or 0) < tonumber(ARGV[i + 1]) then
        redis.call('SET', key, ARGV[i + 1], 'EX', ARGV[1])
        raised = raised + 1
    end
end
return raised
"""


async def tidy_partitions(db: asyncpg.Pool) -> None:
    await db.execute("SELECT ensure_trace_partitions($1)", PARTITION_DAYS_AHEAD)
    oldest = datetime.now(IST).date() - timedelta(days=KEEP_DAYS)
    names = await db.fetch(
        # Not inhrelid::regclass, which turns into a bare number when another worker drops the table
        # in this very moment.
        "SELECT relname FROM pg_inherits JOIN pg_class ON pg_class.oid = inhrelid"
        " WHERE inhparent = 'traces'::regclass"
    )
    for (name,) in names:
        if name < f"traces_{oldest:%Y%m%d}":  # the names sort like the days
            async with db.acquire() as conn, conn.transaction():
                # Dropping stops everybody who uses `traces`, and waiting for it does too. So
                # give up when a long query is in the way, and try again in an hour.
                await conn.execute("SET LOCAL lock_timeout = '3s'")
                # One worker at a time, with the lock that create_trace_partition() takes as well.
                # Two that drop the same table at once can fail inside Postgres.
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext('create_trace_partition'))"
                )
                # IF EXISTS, because another worker may have been faster.
                await conn.execute(f"DROP TABLE IF EXISTS {name}")
            log.info("Dropped the partition %s", name)


async def delete_expired_answers(db: asyncpg.Pool) -> None:
    """The gateway does not look at them any more. This only gives the space back."""
    await db.execute("DELETE FROM cache_entries WHERE expires_at < now()")


async def delete_old_experiments(db: asyncpg.Pool) -> None:
    """Votes and shadow results, as old as the traces that are dropped. The report shows 30 days."""
    for table in ("feedback", "shadow_results"):
        await db.execute(
            f"DELETE FROM {table} WHERE created_at < now() - make_interval(days => $1)",  # noqa: S608
            KEEP_DAYS,
        )


async def restore_budgets(redis: Redis, db: asyncpg.Pool) -> None:
    """Lift every counter of spent money that is lower than what the traces add up to.

    This is for a Redis that lost its data (R19). Setting only the missing keys would be too late
    as soon as one new request had been charged: its few paise would then count as the whole month.
    Raising them is right in that case too, and never lowers a counter.

    It cannot count a request twice, because the gateway charges it before it sends the trace.
    What it can miss is what never became a trace, or is still on its way: the next check has it.
    """
    if await redis.exists(BUDGETS_CHECKED):
        return
    now = datetime.now(IST)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    least: dict[str, int] = {}
    all_teams = 0
    for row in await db.fetch(SPENT, today.replace(day=1), today):
        # counters() is what the gateway uses, so both always mean the same keys.
        spend, tokens, spend_today = counters(TraceEvent("", now, team_id=row["team_id"]))
        least[spend], least[tokens] = micro(row["month"]), row["tokens"]
        all_teams += micro(row["today"])
        least[spend_today] = all_teams
    if least:
        raised = await redis.eval(RAISE, len(least), *least, KEEP_COUNTERS_S, *least.values())
        if raised:
            log.warning("Raised %d budget counters to what the traces show", raised)
    await redis.set(BUDGETS_CHECKED, 1, ex=CHECK_BUDGETS_EVERY_S)


async def every(seconds: float, work: Callable[[], Awaitable[None]]) -> None:
    while True:
        try:
            await work()
        except Exception as exc:  # a store is away, and there is a next time
            log.warning("%s has to wait: %s", work.__name__, type(exc).__name__)
        await asyncio.sleep(seconds)
