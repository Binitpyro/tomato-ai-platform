"""Runs eval jobs from the queue and stores their scores."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI

from common.service import create_app
from eval_runner.refunds import store_once
from eval_runner.runner import ANSWER_LIMIT_S, Runner

GATEWAY_URL = "http://gateway:8000"  # the name inside Docker; Caddy is only for the outside


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    state = app.state
    await store_once(state.db)
    async with httpx.AsyncClient(base_url=GATEWAY_URL, timeout=ANSWER_LIMIT_S) as http:
        runner = Runner(state.db, state.redis, http, state.settings.free_tier_limits)
        task = asyncio.create_task(runner.work())
        try:
            yield
        finally:
            task.cancel()
            await asyncio.wait([task])


app = create_app("eval_runner", lifespan)
