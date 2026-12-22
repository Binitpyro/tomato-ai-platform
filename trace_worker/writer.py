"""Moves events from the Redis Stream into the `traces` table: every one of them, and each once.

An entry leaves the stream only after its row is committed. So whatever fails in between, the entry
comes again, and a row that is already there is simply skipped.
"""

import asyncio
import json
import logging
from datetime import datetime, timedelta
from typing import Any

import asyncpg
from redis.asyncio import Redis
from redis.exceptions import ResponseError

from common.config import IST
from common.trace import TRACE_GROUP, TRACE_STREAM, TraceEvent, dropped_key
from trace_worker.housekeeping import KEEP_DAYS

log = logging.getLogger(__name__)

BATCH = 500
# Collect events for this long, so that a busy second is one INSERT and not hundreds.
PAUSE_S = 1
# An entry that a worker took and did not finish in this time is taken over. Being too early does
# no harm, because a second INSERT of the same row does nothing.
ABANDONED_MS = 10_000
# One name for all workers. Redis gives each entry to one caller anyway, and names made from
# container ids would pile up with every deploy.
CONSUMER = "worker"

# Field names of an event are the column names, so Postgres can read the JSON by itself. It skips
# fields it does not know, which a newer gateway may send in the middle of a deploy.
INSERT = """
INSERT INTO traces SELECT * FROM jsonb_populate_recordset(NULL::traces, $1::jsonb)
ON CONFLICT DO NOTHING
"""
# The other way round: what an older gateway does not send yet.
DEFAULTS = json.loads(TraceEvent(trace_id="", started_at=datetime.now(IST)).to_json())
del DEFAULTS["trace_id"], DEFAULTS["started_at"]

# Problems of the row itself: a value that does not fit, or a rule of the table. With any other
# error, such as a full disk, the row is fine and must wait.
BAD_ROW = (
    asyncpg.DataError,
    asyncpg.IntegrityConstraintViolationError,
    asyncpg.ProgramLimitExceededError,
)

Entry = tuple[str, dict[str, str]]  # the id that Redis gave it, and its fields


class Writer:
    def __init__(self, redis: Redis, db: asyncpg.Pool) -> None:
        self._redis = redis
        self._db = db
        self._entries: list[Entry] = []  # taken from the stream and not finished yet

    async def step(self) -> int:
        """Store one batch and return its size. After an error, the next call goes on with it."""
        self._entries = self._entries or await self._take()
        if not self._entries:
            return 0
        await self._store([(entry_id, read(fields)) for entry_id, fields in self._entries])
        async with self._redis.pipeline(transaction=True) as step:
            ids = [entry_id for entry_id, _ in self._entries]
            step.xack(TRACE_STREAM, TRACE_GROUP, *ids)
            step.xdel(TRACE_STREAM, *ids)  # so the length of the stream is what still waits
            await step.execute()
        size = len(self._entries)
        self._entries = []
        return size

    async def _take(self) -> list[Entry]:
        """What a crashed worker left behind, or else what is new."""
        try:
            _, entries, _ = await self._redis.xautoclaim(
                TRACE_STREAM, TRACE_GROUP, CONSUMER, ABANDONED_MS, count=BATCH
            )
            if not entries:
                answer = await self._redis.xreadgroup(
                    TRACE_GROUP, CONSUMER, {TRACE_STREAM: ">"}, count=BATCH
                )
                entries = answer[0][1] if answer else []
        except ResponseError as exc:
            if not str(exc).startswith("NOGROUP"):
                raise
            # The very first start, or Redis lost its data. "0" also reads what is waiting already.
            await self._redis.xgroup_create(TRACE_STREAM, TRACE_GROUP, "0", mkstream=True)
            return []
        return entries

    async def _store(self, rows: list[tuple[str, dict[str, Any] | None]]) -> None:
        good = [row for _, row in rows if row]
        try:
            await self._db.execute(INSERT, good)
        except BAD_ROW:
            # One of them spoils the whole INSERT, so each row gets its own.
            rows = [(entry_id, row if row and await self._store_one(row) else None)
                    for entry_id, row in rows]  # fmt: skip
        if lost := [entry_id for entry_id, row in rows if row is None]:
            # No word about the content: it may hold personal data.
            log.error("Skipped %d traces that cannot be stored: %s", len(lost), lost[:5])
            await self._redis.incrby(dropped_key(), len(lost))
            await self._redis.expire(dropped_key(), 7 * 24 * 3600)

    async def _store_one(self, row: dict[str, Any]) -> bool:
        try:
            await self._make_partition(row)
            await self._db.execute(INSERT, [row])
        except BAD_ROW:
            return False
        return True

    async def _make_partition(self, row: dict[str, Any]) -> None:
        """For an event that is older than the database, for example after a new start of it."""
        try:
            day = datetime.fromisoformat(row["started_at"]).astimezone(IST).date()
        except (KeyError, TypeError, ValueError):
            return  # the INSERT will refuse it
        today = datetime.now(IST).date()
        if today - timedelta(days=KEEP_DAYS) <= day <= today:
            await self._db.execute("SELECT create_trace_partition($1)", day)


def read(fields: dict[str, str]) -> dict[str, Any] | None:
    """The event of an entry as one row, or None when it is not an event at all."""
    try:
        event = json.loads(fields["event"])
        # Postgres cannot store a zero byte, and the name of a model comes from the caller.
        event = {k: v.replace("\0", "") if isinstance(v, str) else v for k, v in event.items()}
    except (KeyError, ValueError, AttributeError, RecursionError):
        return None
    return DEFAULTS | event


async def write_traces(redis: Redis, db: asyncpg.Pool) -> None:
    writer = Writer(redis, db)
    while True:
        size = 0
        try:
            size = await writer.step()
        except Exception as exc:  # a store is away, and the entries are safe in the stream
            log.warning("Traces are waiting: %s", type(exc).__name__)
        if size < BATCH:
            await asyncio.sleep(PAUSE_S)
