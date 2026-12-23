"""Trying another model on a route: A/B tests, votes on answers, and shadow traffic.

An A/B test gives a share of the real requests to model B. Shadow traffic sends a copy of a request
to a candidate after the customer has the real answer, and only compares the two.
control/experiments.py starts both and shows the results.
"""

import asyncio
import hashlib
import json
import logging
import random
import time
from dataclasses import replace
from decimal import Decimal
from typing import Annotated, Literal

import asyncpg
from fastapi import APIRouter, Request
from pydantic import BaseModel, Field, ValidationError
from starlette.datastructures import State

from common.db import redis_or_none
from common.errors import GatewayError
from common.pricing import cost_inr
from common.providers.base import ProviderError
from common.schemas import ResponseMessage
from common.trace import new_trace
from gateway import cache, limits
from gateway.auth import Route
from gateway.budgets import KEEP_COUNTERS_S, counters, micro
from gateway.router import Call, Router, chaos_providers
from gateway.stream import ProviderAnswer

log = logging.getLogger(__name__)

api = APIRouter()

# ---------------------------------------------------------------- A/B tests


def assign_arm(call: Call, router: Router) -> None:
    """Put the request into arm A or B, if its route has a running A/B test.

    A is the route as it is. B is the same route with the other model in front, so all others can
    still take over when that model fails.
    """
    split = call.route.ab_split
    if not split or "ended_at" in split:
        return
    # Whoever names a model or tests a failure has decided already who shall answer.
    if chaos_providers(call.headers) or any(call.names(model) for model in router.models()):
        return
    # The same person always gets the same model. Not by API key: one app has one key, so all of its
    # customers would be in the same arm.
    person = call.req.user or call.headers.get("x-tomato-session")
    if person:
        # With the team, the route and the model, so that two tests do not pick the same people.
        place = place_of(call.caller.team_id, call.trace.route, split["model"], person)
    else:
        place = random.random()  # noqa: S311 - no secret
    if place >= split["share"]:
        call.trace.ab_arm = "a"
        return
    call.trace.ab_arm = "b"
    only = call.route.models  # empty means all
    call.route = replace(
        call.route, first=split["model"], models=[*only, split["model"]] if only else only
    )


def place_of(*who: object) -> float:
    """Always the same number from 0 to 1 for the same words, and evenly spread over all others."""
    digest = hashlib.sha256(json.dumps(who).encode()).digest()
    return int.from_bytes(digest[:8]) / 2**64


# ---------------------------------------------------------------- votes

# Traces reach Postgres one or two seconds after the answer, and a quick vote can be faster.
WAIT_FOR_TRACE_S = 3
LOOK_EVERY_S = 0.5
VOTE_LIMIT_S = 2

# Stores nothing when this team has no such request. The last vote counts.
VOTE = """
INSERT INTO feedback (team_id, trace_id, score)
SELECT team_id, trace_id, $3 FROM traces WHERE trace_id = $2 AND team_id = $1
ON CONFLICT (team_id, trace_id) DO UPDATE SET score = EXCLUDED.score, created_at = now()
RETURNING score
"""


class Vote(BaseModel):
    trace_id: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
    score: Literal[1, -1]


@api.post("/v1/feedback")
async def feedback(request: Request) -> dict[str, str | int]:
    """Thumbs up or down for one answer."""
    state = request.app.state
    caller = await state.keys.caller(request.headers.get("authorization"))
    rule = f"this key allows {caller.rpm} requests per minute"
    await limits.count_request(state.redis, f"rl:{caller.key_id}", caller.rpm, rule)
    try:
        vote = Vote.model_validate_json(await request.body())
    except ValidationError:
        problem = "Send the X-Request-Id of an answer as trace_id, and 1 or -1 as score."
        raise GatewayError("invalid_request", problem) from None
    give_up_at = time.monotonic() + WAIT_FOR_TRACE_S
    while not await state.db.fetchval(
        VOTE, caller.team_id, vote.trace_id, vote.score, timeout=VOTE_LIMIT_S
    ):
        if time.monotonic() > give_up_at:
            raise GatewayError("not_found", "Your team has no request with this trace_id.")
        await asyncio.sleep(LOOK_EVERY_S)
    return {"trace_id": vote.trace_id, "score": vote.score}


# ---------------------------------------------------------------- shadow traffic

# In each worker. What comes on top is dropped and not queued, so a slow candidate cannot pile up
# work. The report only needs a sample.
MAX_SHADOWS = 4
_shadows: set[asyncio.Task] = set()

# Only the beginning of a long answer is compared. A vector takes 1 ms per token, on the thread
# that also checks for blocked topics.
COMPARED_CHARS = 600

SAVE_LIMIT_S = 2
SAVE = """
INSERT INTO shadow_results (trace_id, team_id, route, candidate_model, latency_ms, cost_inr,
                            similarity, error_code, live_model, live_latency_ms, live_cost_inr)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
"""

# Hold back the highest price before the call, in one step, so that several candidates at once
# cannot pass the daily cap together.
# KEYS: money of all teams today. ARGV: the price, the cap, how long to keep the counter.
HOLD = """
if tonumber(redis.call('GET', KEYS[1]) or 0) + ARGV[1] > tonumber(ARGV[2]) then return 0 end
redis.call('INCRBY', KEYS[1], ARGV[1])
redis.call('EXPIRE', KEYS[1], ARGV[3])
return 1
"""


def start_shadow(state: State, call: Call, live: ProviderAnswer) -> None:
    """Called after the last byte. Decides whether a candidate gets this request too."""
    route = call.route
    if (
        not route.shadow_model
        or random.random() >= route.shadow_rate  # noqa: S311 - no secret
        or call.trace.status != "ok"
        or call.caller.kind != "normal"
        or call.req.has_images
        or chaos_providers(call.headers)
        or live.model.id == route.shadow_model  # it would be compared with itself
        or len(_shadows) >= MAX_SHADOWS
    ):
        return
    task = cache.in_background(shadow(state, call, live))
    _shadows.add(task)
    task.add_done_callback(_shadows.discard)


async def shadow(state: State, call: Call, live: ProviderAnswer) -> None:
    """Ask the candidate and store how it did. The two texts are compared and never stored."""
    router: Router = state.router
    # The same request on a route that has only the candidate: able() then says whether that model
    # is switched on and can do what this request needs.
    copy = replace(call, answer=None, max_cost_inr=None)
    copy.route = Route("cheapest", [call.route.shadow_model])
    try:
        [model] = router.able(copy)
    except GatewayError:
        return
    # The team does not pay, but the daily cap counts this money too.
    today = counters(new_trace())[2]
    held, paid = micro(copy.worst_cost_inr(model)), 0
    cap = micro(state.settings.daily_spend_cap_inr)
    hold = state.redis.eval(HOLD, 1, today, held, cap, KEEP_COUNTERS_S)
    if not await redis_or_none(hold, always_ask=True):
        return  # the cap is reached, or Redis is away and nobody can tell
    try:
        answer = await router.shadow_answer(copy, model)
        if not answer:
            return
        try:
            await answer.begin()
            await answer.read_to_end()
            answer.usage()
        except ProviderError:
            pass  # answer.error knows why
        finally:
            await answer.aclose()
        # A failed attempt has no tokens and costs nothing, as for customers.
        cost = cost_inr(model, answer.attempt.tokens_in, answer.attempt.tokens_out)
        paid = micro(cost)
    finally:
        await redis_or_none(state.redis.incrby(today, paid - held), always_ask=True)
    await save(state.db, call, live, answer, cost)


async def save(
    db: asyncpg.Pool, call: Call, live: ProviderAnswer, answer: ProviderAnswer, cost: Decimal
) -> None:
    similarity = None
    if not answer.error:
        both = (each.response().choices[0].message for each in (live, answer))
        similarity = await similarity_of(*both)
    usage = live.usage()
    values = [
        call.trace.trace_id,
        call.caller.team_id,
        call.trace.route,
        answer.model.id,
        answer.attempt.latency_ms,
        cost,
        similarity,
        answer.error and answer.error.kind.value,
        live.model.id,
        live.attempt.latency_ms,
        cost_inr(live.model, usage.prompt_tokens, usage.completion_tokens),
    ]
    try:
        await db.execute(SAVE, *values, timeout=SAVE_LIMIT_S)
    except Exception as exc:  # only the type: the message could quote the values
        log.warning("A shadow result was not stored: %s", type(exc).__name__)


async def similarity_of(one: ResponseMessage, other: ResponseMessage) -> float | None:
    """How close two answers are, 1 for the same. None when there was no time to compare them.

    Tool calls must have the same names and arguments. They are only read here, and never run.
    """
    if one.tool_calls or other.tool_calls:
        return float(calls_of(one) == calls_of(other))
    texts = [(message.content or "").strip()[:COMPARED_CHARS] for message in (one, other)]
    if texts[0] == texts[1]:
        return 1.0
    # The cache's way, because it leaves the thread free for the check of blocked topics.
    vectors = [await cache.vector_to_store(text) for text in texts]
    if None in vectors:
        return None
    # Vectors have the length 1, so this is how close their meaning is.
    return sum(a * b for a, b in zip(*map(json.loads, vectors), strict=True))


def calls_of(message: ResponseMessage) -> list[tuple[str, object]]:
    """The names and arguments. Spaces and the order of the arguments do not matter."""
    calls = []
    for call in message.tool_calls or []:
        try:
            arguments = json.loads(call.function.arguments or "{}")
        except ValueError:
            arguments = call.function.arguments
        calls.append((call.function.name, arguments))
    return calls
