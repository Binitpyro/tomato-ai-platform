"""The control plane: admin UI, dashboard, prompt registry and eval reports."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from common.service import create_app
from control import dashboard, evals, prompts, traces


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    state = app.state
    async with await dashboard.open_readonly(state.settings) as state.readonly:
        state.dashboard = dashboard.Dashboard(state.readonly, state.redis, state.settings)
        yield


app = create_app("control", lifespan)
app.include_router(dashboard.api)
app.include_router(traces.api)
app.include_router(prompts.api)
app.include_router(evals.api)
app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"))
