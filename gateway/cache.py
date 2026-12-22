"""Answers a question that this team has asked before, without calling a provider.

First the same request again, found by its hash. Then the same question in other words, when all of
this is true:
1. Everything around the question is equal: team, model, system prompt, earlier turns, tools...
2. The words that matter are equal and in the same order, see signature().
3. The meaning is at least as close as the team's threshold asks for.

A wrong answer is far worse than a miss, so every doubt is a miss. And no trouble in here may ever
reach the caller: without the cache a request only takes longer.
"""

import asyncio
import hashlib
import json
import logging
import re
import time
from collections.abc import AsyncGenerator, Coroutine
from contextlib import aclosing
from dataclasses import dataclass
from typing import Any

import anyio
import asyncpg
from redis.asyncio import Redis

from common.db import redis_or_none
from common.pii import redact
from common.pricing import cost_inr
from common.schemas import SSE_DONE, ChatRequest, ChatResponse, new_completion_id
from gateway import embed
from gateway.router import Call, chaos_providers
from gateway.stream import ProviderAnswer

log = logging.getLogger(__name__)

# How long a request waits at most. Usually it is about 1 ms for each, and 25 ms when there is an
# entry to compare the meaning with.
FIND_LIMIT_S = 0.2
STORE_LIMIT_S = 0.05

# Vectors for new answers may use a twentieth of one core. Without a limit, 50 streams of new
# questions need a third more processor time. After a quiet time, about ten come at once.
VECTOR_SHARE = 0.05
VECTOR_CREDIT_S = 6
VECTOR_LIMIT_S = 3  # how long one may wait for its turn, which delays nobody

# Above OpenAI's default, the caller asks for variety. An identical repeat is still answered.
MAX_TEMPERATURE = 1.0

# These change how an answer is sent and not what it says. No provider gets to see `user`, and a
# stored prompt is part of the messages by now.
NOT_IN_KEY = {"stream", "stream_options", "user", "prompt"}

# ---------------------------------------------------------------- which words matter

# Different ways to ask the same, brought to one form. The order matters.
SAME_PHRASES = [
    (re.compile(rf"\b(?:{pattern})\b"), short)
    for pattern, short in (
        # "Can you tell me your refund policy?" is "What is your refund policy?"
        (r"(?:(?:can|could|would) you )?(?:please )?(?:(?:tell|show|give) me|explain)", ""),
        (r"how (?:do|can|could|to)|i want to|i would like to|i'd like to", "how"),
        (r"what is|what are|what's", ""),
        (r"which", "what"),
        (r"how much time", "how long"),
        (r"right now", "now"),
        (r"update my", "change my"),
    )
]

# Words that may be missing or different. It lists what is harmless and not what is dangerous
# (numbers, names, "not", "cancel"), because nobody can list every dangerous word.
FILLER = frozenset(
    """
    a an the this that these those it its there i i'm my we our
    am is are be do does can could to of for with about and so
    please kindly want get know possible possibly any some
    hi hello hey dear thanks thank ok okay
    """.split()
)

# Here begins a text to work on, as in "Correct this: he do it". In there, every letter counts.
MATERIAL = re.compile(
    r"""[:"\n\u201c\u2018] | (?<!\S)'
    | \b(?:translate|correct|rewrite|rephrase|repeat|say|spell|count)\b""",
    re.VERBOSE | re.IGNORECASE,
)


def signature(text: str) -> str:
    """All words of a question but the filler, in their order. Two questions may share an answer
    only if this is equal.

    The model cannot see these differences: for it, "order 1234" is nearly "order 1243", and "Does
    the rider pay the customer?" is nearly the same the other way round.
    """
    start = material.start() if (material := MATERIAL.search(text)) else len(text)
    text, rest = text[:start], text[start:]
    text = text.lower().replace("\u2019", "'")  # the apostrophe that phones write
    for pattern, short in SAME_PHRASES:
        text = pattern.sub(short, text)
    words = [word.strip(".,;:!?()\"'") or word for word in text.split()]
    return " ".join([word for word in words if word not in FILLER] + ([rest] if rest else []))


# ---------------------------------------------------------------- one request


@dataclass
class Question:
    """What the cache knows about one request."""

    exact_hash: str  # of everything that can change the answer
    context_hash: str = ""  # of the same without the last message
    signature: str = ""
    text: str = ""  # the last message, or "" when only an identical request may share the answer
    found: asyncio.Task[asyncpg.Record | None] | None = None  # the search, for find()
    vector: asyncio.Task[str | None] | None = None  # is being computed for store()


def question_of(call: Call) -> Question | None:
    """None when this request must neither read the cache nor write to it."""
    req, caller = call.req, call.caller
    wish = ",".join(call.headers.getlist("cache-control")).lower()
    if (
        not caller.cache_enabled
        or caller.cache_ttl_s <= 0
        # Without the phone numbers, the questions of two customers look the same.
        or call.private.found
        or "no-cache" in wish
        or "no-store" in wish
        # The caller wants to see how a failure is handled, and a stored answer would hide it.
        or chaos_providers(call.headers)
        or (req.n or 1) > 1
        or not is_text_only(req)
    ):
        return None

    body = req.model_dump(mode="json", exclude=NOT_IN_KEY)
    # The route in the header, or else `model` or the policy of the team, decides who answers.
    route = call.headers.get("x-tomato-route", "").strip()
    who = [caller.team_id, caller.routing_policy, route]
    question = Question(exact_hash=digest(who, body))

    last = req.messages[-1]
    words = signature(last.text)
    if (
        last.role == "user"
        and words  # in "What is that?" none of the words matters, so there is nothing to compare
        and len(last.text) <= embed.SHORT_CHARS
        and (req.temperature or 0) <= MAX_TEMPERATURE
    ):
        del body["messages"][-1]["content"]
        question.context_hash = digest(who, body)
        question.signature, question.text = words, last.text
    return question


def is_text_only(req: ChatRequest) -> bool:
    lists = [message.content for message in req.messages if isinstance(message.content, list)]
    return all(part.type == "text" for parts in lists for part in parts)


def digest(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


# ---------------------------------------------------------------- looking up

# The identical request if there is one. Otherwise any entry of the same group says that a search by
# meaning is worth the time for an embedding. Two queries in one, because with OR Postgres reads all
# entries of the team.
FIND = """
(SELECT true AS is_exact, response, cost_inr FROM cache_entries
 WHERE team_id = $1 AND expires_at > now() AND exact_hash = $2
 ORDER BY id DESC LIMIT 1)
UNION ALL
(SELECT false, NULL, NULL FROM cache_entries
 WHERE team_id = $1 AND expires_at > now()
   AND context_hash = $3 AND entity_sig = $4 AND embedding IS NOT NULL
 LIMIT 1)
ORDER BY is_exact DESC LIMIT 1
"""

# <=> is the cosine distance, so 1 minus it is the similarity.
FIND_NEAREST = """
SELECT response, cost_inr, 1 - (embedding <=> $4) AS similarity FROM cache_entries
WHERE team_id = $1 AND expires_at > now()
  AND context_hash = $2 AND entity_sig = $3 AND embedding IS NOT NULL
ORDER BY embedding <=> $4 LIMIT 1
"""


def ask(db: asyncpg.Pool, call: Call) -> Question | None:
    """Start searching, so that it runs while the topic and the budget are checked. None when the
    request must not use the cache."""
    question = question_of(call)
    if question:
        question.found = in_background(search(db, call, question))
    return question


async def find(redis: Redis, call: Call, question: Question) -> ChatResponse | None:
    """The stored answer, with the trace filled in, or None. Never raises. Call it only when the
    request has passed all checks, because a refused one must not count as a hit."""
    response, trace = None, call.trace
    try:
        # Not wait_for(), which would wait for a hanging database to confirm that it gave up.
        await asyncio.wait([question.found], timeout=FIND_LIMIT_S)
        if row := question.found.result():  # raises if it is not done
            stored = row["response"]
            fresh = {"id": new_completion_id(), "created": int(time.time())}
            response = ChatResponse.model_validate(stored["answer"] | fresh)
            trace.provider, trace.model = stored["provider"], response.model
            trace.cache_hit, trace.saved_inr = True, row["cost_inr"]
        elif question.text:
            # While the provider writes, so that it is ready when the answer gets stored.
            question.vector = in_background(vector_to_store(question.text))
    except Exception as exc:  # only the type: the message could quote the question
        log.warning("Going on without the cache: %s", type(exc).__name__)
    in_background(count(redis, call.caller.team_id, "hits" if response else "misses"))
    return response


async def search(db: asyncpg.Pool, call: Call, question: Question) -> asyncpg.Record | None:
    team, group = call.caller.team_id, (question.context_hash, question.signature)
    row = await db.fetchrow(FIND, team, question.exact_hash, *group)
    if not row or row["is_exact"]:
        return row
    vector = await embed.run(embed.vector, question.text, limit_s=FIND_LIMIT_S)
    if not vector:
        return None
    row = await db.fetchrow(FIND_NEAREST, team, *group, vector)
    return row if row and row["similarity"] >= call.caller.cache_threshold else None


async def count(redis: Redis, team_id: int, result: str) -> None:
    """The hit rate is hits / (hits + misses). Requests that skip the cache are neither."""
    await redis_or_none(redis.hincrby(f"cache:stats:{team_id}", result, 1))


# ---------------------------------------------------------------- storing

# A caller waits for this, so it does not wait for the disk: `synchronous_commit` is off for this
# one statement. If the server loses power, the last answers are gone, and somebody asks again.
INSERT = """
WITH fast AS MATERIALIZED (SELECT set_config('synchronous_commit', 'off', true))
INSERT INTO cache_entries (team_id, exact_hash, context_hash, entity_sig, embedding, response,
                           cost_inr, prompt_id, expires_at)
SELECT $1, $2, $3, $4, $5, $6, $7, $8, now() + make_interval(secs => $9) FROM fast RETURNING id
"""
ADD_VECTOR = "UPDATE cache_entries SET embedding = $2 WHERE id = $1"

# Vectors for new answers are computed one at a time. A check for blocked topics uses the same
# thread, and behind a long queue its time would run out and the topic would slip through.
_turn = anyio.Lock()
# On the clock of time.monotonic(). Every vector moves it on by twenty times what it took.
_paid_until = 0.0
# asyncio forgets a task that nobody holds on to.
_tasks: set[asyncio.Task] = set()


def in_background[T](work: Coroutine[Any, Any, T]) -> asyncio.Task[T]:
    def forget(task: asyncio.Task) -> None:
        _tasks.discard(task)
        # Marks an error as seen. Otherwise Python prints it, when nobody waited for this task.
        _ = task.cancelled() or task.exception()

    task = asyncio.create_task(work)
    _tasks.add(task)
    task.add_done_callback(forget)
    return task


async def vector_to_store(text: str) -> str | None:
    global _paid_until
    with anyio.move_on_after(VECTOR_LIMIT_S):
        async with _turn:
            # Returns at once for a negative number, which means that there is credit left.
            await asyncio.sleep(_paid_until - VECTOR_CREDIT_S - time.monotonic())
            started = time.monotonic()
            vector = await embed.run(embed.vector, text)
            took_s = time.monotonic() - started
            _paid_until = max(_paid_until, started) + took_s / VECTOR_SHARE
            return vector
    return None  # too many are waiting, so this answer is found by identical requests only


async def store(
    db: asyncpg.Pool, call: Call, question: Question, answer: ProviderAnswer, response: ChatResponse
) -> None:
    """Keep a good answer. Never raises.

    Returns when both workers can find it, because the same question may come again as soon as the
    caller has the end of this answer. If that takes too long it goes on in the background.
    """
    if not is_clean(response):
        return
    visible = asyncio.Event()
    in_background(save(db, call, question, answer, response, visible))
    with anyio.move_on_after(STORE_LIMIT_S):
        await visible.wait()


async def save(
    db: asyncpg.Pool,
    call: Call,
    question: Question,
    answer: ProviderAnswer,
    response: ChatResponse,
    visible: asyncio.Event,
) -> None:
    usage, pending = answer.usage(), question.vector
    vector = pending.result() if pending and pending.done() else None
    values = [
        call.caller.team_id,
        question.exact_hash,
        question.context_hash,
        question.signature,
        vector,
        {"provider": answer.model.provider, "answer": response.model_dump()},
        cost_inr(answer.model, usage.prompt_tokens, usage.completion_tokens),
        call.prompt_id,
        call.caller.cache_ttl_s,
    ]
    try:
        async with db.acquire() as conn:
            entry = await conn.fetchval(INSERT, *values)
            visible.set()  # in here, because giving the connection back takes another round trip
        # The answer was faster than its vector, so until now only identical requests find it.
        if pending and not vector and (vector := await pending):
            await db.execute(ADD_VECTOR, entry, vector)
    except Exception as exc:
        log.warning("An answer was not stored: %s", type(exc).__name__)
    finally:
        visible.set()


def is_clean(response: ChatResponse) -> bool:
    """Whether the answer is complete, and good for everybody who asks the same."""
    if len(response.choices) != 1:
        return False
    choice = response.choices[0]
    text = choice.message.content or ""
    return bool(
        choice.finish_reason == "stop"
        and not choice.message.tool_calls  # it must run again, not be repeated
        and text.strip()
        and redact(text) == text  # a model can write a phone number that nobody sent
    )


async def store_before_end(
    events: AsyncGenerator[str], db: asyncpg.Pool, call: Call, question: Question, answer: Any
) -> AsyncGenerator[str]:
    """Pass a stream on, but store the answer before its last event goes out.

    A stream that breaks off has no such event, so half an answer is never stored.
    """
    async with aclosing(events):
        async for event in events:
            if event is SSE_DONE:
                await store(db, call, question, answer, answer.response())
            yield event
