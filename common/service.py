"""The shape every service shares: start-up, shutdown and /healthz."""

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager, nullcontext

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from redis.asyncio import Redis

from common.config import get_settings
from common.db import create_pool, give_up_after, prepare_database
from common.errors import install_error_handlers

log = logging.getLogger(__name__)

Lifespan = Callable[[FastAPI], AbstractAsyncContextManager[None]]


def create_app(name: str, lifespan: Lifespan | None = None) -> FastAPI:
    """Build a service with `app.state.settings`, `app.state.db` and `app.state.redis` ready.

    `lifespan` is the service's own start and stop code. It runs after the stores are connected
    and stops before they close, so background tasks belong there.
    """

    @asynccontextmanager
    async def run(app: FastAPI) -> AsyncIterator[None]:
        settings = get_settings()
        await prepare_database(settings)
        app.state.settings = settings
        app.state.db = await create_pool(settings.database_url)
        app.state.redis = Redis.from_url(settings.redis_url, decode_responses=True)
        try:
            async with lifespan(app) if lifespan else nullcontext():
                yield
        finally:
            await app.state.redis.aclose()
            await app.state.db.close()

    # No public API docs pages: the control plane and the hooks should not advertise themselves.
    app = FastAPI(title=name, lifespan=run, docs_url=None, redoc_url=None, openapi_url=None)
    install_error_handlers(app)

    @app.get("/healthz")
    async def healthz() -> JSONResponse:
        try:
            await give_up_after(2, app.state.db.fetchval("SELECT 1"))
            async with asyncio.timeout(2):
                await app.state.redis.ping()
        except Exception as exc:  # any failure at all means "not healthy"
            log.warning("healthz failed: %s", type(exc).__name__)
            return JSONResponse({"service": name, "status": "unavailable"}, status_code=503)
        return JSONResponse({"service": name, "status": "ok"})

    return app
