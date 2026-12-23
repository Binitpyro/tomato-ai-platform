"""The data plane: every LLM call goes through this service."""

import asyncio
import gc
import json
import time
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager
from dataclasses import replace
from decimal import Decimal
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
from common.pii import redact
from common.pricing import cost_inr, load_catalog
from common.schemas import ChatRequest, ChatResponse
from common.service import create_app
from common.trace import TraceEvent, emit, new_trace
from gateway import budgets, cache, embed, experiments, guard, hooks, limits, prompts
from gateway.auth import Caller, KeyStore
from gateway.flusher import flushing
from gateway.providers import create_adapters
from gateway.router import Call, Router
from gateway.stream import TOTAL_TIMEOUT_S, EventStream, ProviderAnswer, relay, replay

STARTED_AT = int(time.time())
CLIENT_GONE = 499  # not a real HTTP status: nginx's way to log that the caller hung up

api = APIRouter()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    models = await load_catalog(app.state.db)
    adapters = create_adapters(app.state.settings, models.values())
    app.state.keys = KeyStore(app.state.db)
    app.state.prompts = prompts.PromptStore(app.state.db)
    app.state.router = Router(
        models, adapters, app.state.redis, app.state.settings.free_tier_limits
    )
    # Loads the embedding model and its vectors now. The first request about a blocked topic would
    # otherwise need more than its time limit, and the topic would slip through.
    await embed.run(guard.meant_topic, "hello", ("food",))
    # What is loaded by now stays for ever. Python would look through all of it at every full
    # clean-up of its memory, and all streams of this worker would wait 30 ms.
    gc.collect()
    gc.freeze()
    try:
        forget = app.state.keys.forget, app.state.prompts.forget
        async with flushing(app.state.redis), prompts.forgetting(app.state.redis, *forget):
            yield
    finally:
        for adapter in adapters.values():
            await adapter.aclose()


@api.get("/v1/models")
async def list_models(request: Request) -> dict[str, Any]:
    caller = await request.app.state.keys.caller(request.headers.get("authorization"))
    names = [(name, "tomato") for name in ("auto", *caller.routes)]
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
    # Redacted, because somebody will use a phone number as the name of a session.
    session = redact(request.headers.get("x-tomato-session", ""))[:200]
    trace = new_trace(session_id=session or None)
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
        check = guard.json_check(call.req)  # needs the schema as the caller wrote it
        guard.hide_personal_data(call)
        experiments.assign_arm(call, state.router)
        question = cache.ask(state.db, call)  # searches while the next two steps run
        await guard.refuse_blocked_topics(call)
        # A caller who hangs up is noticed only in the next step, so this one is never cut off
        # half-way, and finish() gives back what it held.
        cap = state.settings.daily_spend_cap_inr
        await budgets.reserve(state.redis, call, state.router.able(call), cap)
        response = await cache.find(state.redis, call, question) if question else None
        answer = None  # a stored one costs nothing: finish() gives back what the budget held
        if response:
            headers["x-tomato-cache"] = "hit"
        else:
            # No header is sent before this returns, so a total failure is still a real 429 or 502.
            # JSON is checked before the caller sees any of it, so it is always read to the end.
            whole = not stream or check is not None
            answer = await unless_disconnected(request, state.router.answer(call, whole=whole))
            response = guard.restore(answer.response(), call.private) if whole else None
            if check and (bad := check.bad_choice(response, call.private)):
                answer, response = await repair(request, call, answer, check, *bad, started)
            if question and response:
                await cache.store(state.db, call, question, answer, response)
    except (Exception, asyncio.CancelledError) as exc:  # a deploy cancels what still runs
        trace.status = "error"
        trace.http_status, trace.error_code = describe(exc)
        # What a provider has written is paid for, also when nobody can use it.
        begun = call.answer if call else None
        if isinstance(exc, ClientDisconnect):  # nobody is left to read this
            return Response(status_code=CLIENT_GONE, background=BackgroundTask(done, begun))
        if isinstance(exc, GatewayError):
            headers = exc.headers | headers
            task = BackgroundTask(done, begun)
            return JSONResponse(exc.body(), exc.status, headers, background=task)
        await done(begun)
        exc.headers = headers  # for on_crash() in common/errors.py
        raise

    if not stream:
        task = BackgroundTask(done, answer, call)
        return JSONResponse(response.model_dump(), headers=headers, background=task)
    trace.ttfb_ms = elapsed_ms(started)
    # The state of a stream whose caller hangs up now. relay() changes it when it gets further.
    trace.status, trace.error_code = "partial", "client_disconnected"
    if response:
        events = replay(response, call.req, trace)
    else:
        restorer = guard.ChunkRestorer(call.private) if call.private.found else None
        events = relay(answer, call.req, trace, restorer)
        if question:
            events = cache.store_before_end(events, state.db, call, question, answer)
    return EventStream(events, headers, finish=partial(done, answer, call))


async def read_call(request: Request, caller: Caller, trace: TraceEvent) -> Call:
    """Check the body, and fill in the stored prompt if it names one."""
    try:
        # Read by hand and not by FastAPI, so that a bad key is reported before a bad body, and
        # a missing content type does not matter.
        body = await request.body()
        if name := request.headers.get("x-tomato-prompt", "").strip():
            fields = hooks.read_fields(body)
            fields["prompt"] = fields.get("prompt") or {"id": name}  # the body can say more
            req = ChatRequest.model_validate(fields)
        else:
            req = ChatRequest.model_validate_json(body)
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
    trace.requested_model = hooks.clean_text(redact(req.model)[:200])
    call = Call(req, caller, request.headers, trace)
    if req.prompt:
        await prompts.use_prompt(request.app.state.prompts, call)
    return call


async def repair(
    request: Request,
    call: Call,
    answer: ProviderAnswer,
    check: guard.JsonCheck,
    bad: str,
    problem: str,
    started: float,
) -> tuple[ProviderAnswer, ChatResponse]:
    """Ask once more, because the JSON does not fit. Whatever goes wrong now is a 422.

    For the budget these are two requests, one after the other: the first answer is paid for, and
    then the second needs money of its own. So nothing has to be held back for a repair that most
    requests never need.
    """
    state, trace = request.app.state, call.trace
    trace.repair_attempted = True
    await pay(state, trace, answer)
    problem = call.private.hide_again(problem)[: guard.MAX_PROBLEM_CHARS]  # it quotes the answer
    again = guard.repair_call(call, bad, problem)
    again.route = call.route  # the arm of an A/B test is only in there
    try:
        cap = state.settings.daily_spend_cap_inr
        await budgets.reserve(state.redis, again, state.router.able(again), cap)
        # Both calls together keep the promise that nobody waits longer than this.
        with anyio.fail_after(TOTAL_TIMEOUT_S - elapsed_ms(started) / 1000):
            answer = await unless_disconnected(request, state.router.answer(again, whole=True))
        again.answer = answer  # the router leaves it out when the answer is empty
    except (GatewayError, TimeoutError) as exc:
        reason = exc.message if isinstance(exc, GatewayError) else "the time is up"
        problem = f"The answer does not fit: {problem}. It could not be repaired: {reason}"
        raise GatewayError("schema_validation_failed", problem) from None
    finally:
        call.answer = again.answer  # the first one is paid, so finish() must see only this one
    response = guard.restore(answer.response(), call.private)
    if bad_again := check.bad_choice(response, call.private):
        problem = call.private.hide_again(bad_again[1])[: guard.MAX_PROBLEM_CHARS]
        problem = f"The answer does not fit, also after one repair: {problem}"
        raise GatewayError("schema_validation_failed", problem)
    return answer, response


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
    state: State,
    trace: TraceEvent,
    started: float,
    answer: ProviderAnswer | None = None,
    call: Call | None = None,
) -> None:
    """Runs once for every request, after the last byte, so nothing in here can slow one down.
    `call` is there only when the request was answered.

    Overhead is everything but the provider calls: before the first, between them and after the
    last. ProviderAnswer explains what the latency of a call covers.
    """
    trace.latency_ms = elapsed_ms(started)
    in_calls = sum(attempt.latency_ms for attempt in trace.attempts)
    trace.overhead_ms = max(0.0, trace.latency_ms - in_calls)
    try:
        await pay(state, trace, answer)
    finally:
        emit(trace)  # whatever goes wrong above, no request may be missing from the traces
        await state.router.record(trace, answer)
    if call and answer:
        experiments.start_shadow(state, call, answer)


async def pay(state: State, trace: TraceEvent, answer: ProviderAnswer | None) -> None:
    """Charge one answer, if there is one, and give back what the budget held for it.

    The trace adds up all answers of a request, and the bill has only this one.
    """
    bill = replace(trace, tokens_in=0, tokens_out=0, cost_inr=Decimal(0))
    if answer:
        await answer.aclose()
        usage = answer.usage()
        bill.tokens_in, bill.tokens_out = usage.prompt_tokens, usage.completion_tokens
        bill.cost_inr = cost_inr(answer.model, bill.tokens_in, bill.tokens_out)
        trace.provider, trace.model = answer.model.provider, answer.model.id
        trace.usage_estimated |= answer.usage_estimated
        trace.tokens_in += bill.tokens_in
        trace.tokens_out += bill.tokens_out
        trace.cost_inr += bill.cost_inr
    if trace.team_id:  # an unknown key has no budget
        await budgets.settle(state.redis, bill)


def elapsed_ms(started: float) -> float:
    return (time.perf_counter() - started) * 1000


def build_app(settings: Settings) -> FastAPI:
    app = create_app("gateway", lifespan)
    app.include_router(api)
    app.include_router(experiments.api)
    if settings.tomato_eval_hooks:
        app.include_router(hooks.api)
    return app


app = build_app(get_settings())
