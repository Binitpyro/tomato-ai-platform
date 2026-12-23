"""The control plane: admin UI, dashboard, prompt registry and eval reports."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from common.service import create_app
from control import dashboard, evals, experiments, prompts, teams, traces


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # Python shows warnings only, and who changed what is not a warning.
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    state = app.state
    async with await dashboard.open_readonly(state.settings) as state.readonly:
        state.dashboard = dashboard.Dashboard(state.readonly, state.redis, state.settings)
        yield


class SafePages:
    """Headers for every answer. No other website may show our pages in a frame, where an admin
    could press a hidden button. And a browser runs only the scripts that we serve ourselves, so
    HTML in the name of a team could do nothing even if we forgot to escape it."""

    HEADERS = {
        "Content-Security-Policy": "default-src 'self'; base-uri 'none'; form-action 'self';"
        " frame-ancestors 'none'",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "same-origin",
    }

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def send_safely(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers.update(self.HEADERS)
                if not scope["path"].startswith("/static/"):
                    headers["Cache-Control"] = "no-store"  # an answer can hold a new key
            await send(message)

        await self.app(scope, receive, send_safely)


app = create_app("control", lifespan)
app.add_middleware(SafePages)
app.include_router(dashboard.api)
app.include_router(teams.api)
app.include_router(traces.api)
app.include_router(prompts.api)
app.include_router(evals.api)
app.include_router(experiments.api)
app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"))
