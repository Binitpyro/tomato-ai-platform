"""Moves trace events from the Redis stream into Postgres."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from common.service import create_app
from trace_worker.housekeeping import (
    EXPIRED_EVERY_S,
    LOOK_EVERY_S,
    PARTITIONS_EVERY_S,
    delete_expired_answers,
    delete_old_experiments,
    every,
    restore_budgets,
    tidy_partitions,
)
from trace_worker.writer import write_traces


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    redis, db = app.state.redis, app.state.db

    async def tidy() -> None:
        await tidy_partitions(db)

    async def expire() -> None:
        await delete_expired_answers(db)
        await delete_old_experiments(db)

    async def restore() -> None:
        await restore_budgets(redis, db)

    # None of them ever ends or raises. What a stopped INSERT leaves behind is still in the stream.
    tasks = [
        asyncio.create_task(write_traces(redis, db)),
        asyncio.create_task(every(PARTITIONS_EVERY_S, tidy)),
        asyncio.create_task(every(EXPIRED_EVERY_S, expire)),
        asyncio.create_task(every(LOOK_EVERY_S, restore)),
    ]
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.wait(tasks)


app = create_app("trace_worker", lifespan)
