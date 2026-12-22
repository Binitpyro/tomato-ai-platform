"""The data plane: every LLM call goes through this service."""

import asyncio
import json
import time
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager
from functools import partial
from typing import Any

import anyio
from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse, Response
from pydantic import ValidationError
from starlette.background import BackgroundTask
from starlette.datastructures import State
from starlette.requests import ClientDisconnect

from common.config import Settings, get_settings
from common.errors import GatewayError
from common.pricing import cost_inr, load_catalog
from common.schemas import ChatRequest
from common.service import create_app
from common.trace import TraceEvent, emit, new_trace
from gateway import budgets, hooks, limits
from gateway.auth import Caller, KeyStore
from gateway.flusher import flushing
from gateway.providers import create_adapters
from gateway.router import Call, Router
from gateway.stream import EventStream, ProviderAnswer, relay

STARTED_AT = int(time.time())
CLIENT_GONE = 499  # not a real HTTP status: nginx's way to log that the caller hung up

api = APIRouter()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    models = await load_catalog(app.state.db)
    adapters = create_adapters(app.state.settings, models.values())
    app.state.keys = KeyStore(app.state.db)
    app.state.router = Router(
        models, adapters, app.state.redis, app.state.settings.free_tier_limits
    )
    try:
        async with flushing(app.state.redis):
            yield
    finally:
        for adapter in adapters.values():
            await adapter.aclose()


@api.get("/v1/models")
async def list_models(request: Request) -> dict[str, Any]:
    await request.app.state.keys.caller(request.headers.get("authorization"))
    names = [("auto", "tomato")]
    names += [(model.id, model.provider) for model in request.app.state.router.models()]
    return {
        "object": "list",
        "data": [
            {"id": name, "object": "model", "created": STARTED_AT, "owned_by": owner}
            for name, owner in names
        ],
    }


@api.post("/v1/chat/completions")
async def chat_completions(request: Request) -> Response:
    started = time.perf_counter()
    trace = new_trace(session_id=request.headers.get("x-tomato-session", "")[:200] or None)
    headers = {"x-request-id": trace.trace_id}  # the OpenAI SDK exposes this one
    state = request.app.state
    done = partial(finish, state, trace, started)
    call: Call | None = None
    try:
        # The trace gets each fact as soon as it is known.
        caller = await state.keys.caller(request.headers.get("authorization"))
        trace.team_id, trace.key_id = caller.team_id, caller.key_id
        # From here on every answer says how many requests are left, errors too.
        rule = f"this key allows {caller.rpm} requests per minute"
        headers |= await limits.count_request(state.redis, f"rl:{caller.key_id}", caller.rpm, rule)
        call = await read_call(request, caller, trace)
        stream = call.req.stream
        # A caller who hangs up is noticed only in the next step, so this one is never cut off
        # half-way, and finish() gives back what it held.
        cap = state.settings.daily_spend_cap_inr
        await budgets.reserve(state.redis, call, state.router.able(call), cap)
        # No header is sent before this returns, so a total failure is still a real 429 or 502.
        answer = await unless_disconnected(request, state.router.answer(call, whole=not stream))
    except (Exception, asyncio.CancelledError) as exc:  # a deploy cancels what still runs
        trace.status = "error"
        trace.http_status, trace.error_code = describe(exc)
        if isinstance(exc, ClientDisconnect):
            # Nobody is left to read this. What the provider had written so far is paid for.
            begun = call.answer if call else None
            return Response(status_code=CLIENT_GONE, background=BackgroundTask(done, begun))
        if isinstance(exc, GatewayError):
            headers = exc.headers | headers
            return JSONResponse(exc.body(), exc.status, headers, background=BackgroundTask(done))
        await done()
        exc.headers = headers  # for on_crash() in common/errors.py
        raise

    if not stream:
        body = answer.response().model_dump()
        return JSONResponse(body, headers=headers, background=BackgroundTask(done, answer))
    trace.ttfb_ms = elapsed_ms(started)
    # The state of a stream whose caller hangs up now. relay() changes it when it gets further.
    trace.status, trace.error_code = "partial", "client_disconnected"
    return EventStream(relay(answer, call.req, trace), headers, finish=partial(done, answer))


async def read_call(request: Request, caller: Caller, trace: TraceEvent) -> Call:
    """Check the body."""
    try:
        # Read by hand and not by FastAPI, so that a bad key is reported before a bad body, and
        # a missing content type does not matter.
        req = ChatRequest.model_validate_json(await request.body())
    except ValidationError as exc:
        # The field and the problem, never the value: it could hold personal data.
        first = exc.errors()[0]
        field = ".".join(str(part) for part in first["loc"])
        message = f"{field}: {first['msg']}" if field else first["msg"]
        raise GatewayError("invalid_request", message) from None
    try:
        req.model_dump_json()  # refuses deep nesting
        json.dumps(req.model_dump(), allow_nan=False)
    except (ValueError, RecursionError):
        # NaN, 1e999 or a hundred nested levels, mostly inside a tool's schema. Python reads them
        # but cannot send them on, which would look like a fault of ours.
        problem = "The body holds a number or a nesting that JSON does not allow."
        raise GatewayError("invalid_request", problem) from None
    trace.requested_model = req.model[:200]
    if req.prompt:
        raise GatewayError("invalid_request", "prompt: the prompt registry is not built yet")
    return Call(req, caller, request.headers, trace)


async def unless_disconnected[T](request: Request, work: Coroutine[Any, Any, T]) -> T:
    """Do the work, but cancel it when the caller hangs up. That closes the provider connection.

    Once a stream has started, Starlette does the same for us. It has to be anyio's way to cancel:
    httpx protects its cleaning up against that one only. With asyncio's task.cancel(), 3,400
    callers who hung up left 156 of the 200 connections to a provider blocked until a restart.
    """
    result: T | None = None
    error: Exception | None = None
    done = False

    async def hang_up() -> None:
        while (await request.receive())["type"] != "http.disconnect":
            pass
        group.cancel_scope.cancel()

    async with anyio.create_task_group() as group:
        group.start_soon(hang_up)
        try:
            result = await work
        except Exception as exc:  # kept, because the group would wrap it in an ExceptionGroup
            error = exc
        done = True
        group.cancel_scope.cancel()  # stop waiting for the caller to hang up
    if error:
        raise error
    if not done:
        raise ClientDisconnect
    return result


def describe(exc: Exception) -> tuple[int, str]:
    """The HTTP status and error code that the trace shows for a failed request."""
    if isinstance(exc, GatewayError):
        return exc.status, exc.code
    if isinstance(exc, ClientDisconnect):
        return CLIENT_GONE, "client_disconnected"
    return 500, "internal_error"


async def finish(
    state: State, trace: TraceEvent, started: float, answer: ProviderAnswer | None = None
) -> None:
    """Runs once for every request, after the last byte, so nothing in here can slow one down.

    Overhead is everything but the provider calls: before the first, between them and after the
    last. ProviderAnswer explains what the latency of a call covers.
    """
    trace.latency_ms = elapsed_ms(started)
    in_calls = sum(attempt.latency_ms for attempt in trace.attempts)
    trace.overhead_ms = max(0.0, trace.latency_ms - in_calls)
    try:
        if answer:
            await answer.aclose()
            usage = answer.usage()
            trace.provider, trace.model = answer.model.provider, answer.model.id
            trace.tokens_in, trace.tokens_out = usage.prompt_tokens, usage.completion_tokens
            trace.usage_estimated = answer.usage_estimated
            trace.cost_inr = cost_inr(answer.model, trace.tokens_in, trace.tokens_out)
        if trace.team_id:  # an unknown key has no budget
            await budgets.settle(state.redis, trace)
    finally:
        emit(trace)  # whatever goes wrong above, no request may be missing from the traces
        await state.router.record(trace, answer)


def elapsed_ms(started: float) -> float:
    return (time.perf_counter() - started) * 1000


def build_app(settings: Settings) -> FastAPI:
    app = create_app("gateway", lifespan)
    app.include_router(api)
    if settings.tomato_eval_hooks:
        app.include_router(hooks.api)
    return app


app = build_app(get_settings())
