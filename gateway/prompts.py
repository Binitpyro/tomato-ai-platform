"""Stored prompts: an app sends a prompt's name and its variables, and this fills in the text.

Which version is live is a label in Postgres. Every gateway worker keeps the prompts it uses in
memory, and a message on the Redis channel `config` makes it forget them, so a promotion counts
within a second.
"""

import asyncio
import json
import logging
import re
import time
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import asyncpg
from redis.asyncio import Redis
from redis.exceptions import RedisError
from referencing import Registry
from referencing.exceptions import Unresolvable

from common.db import give_up_after
from common.errors import GatewayError
from common.pii import redact
from common.schemas import Message, PromptRef
from gateway import auth, guard
from gateway.auth import Caller
from gateway.hooks import clean_text
from gateway.router import Call

log = logging.getLogger(__name__)

CONFIG_CHANNEL = "config"
RETRY_S = 1  # how long to wait after Redis failed
LIVE = "production"  # the label that counts when the caller names neither a version nor a label
CACHE_MAX_PROMPTS = 1000

# {{name}}, and spaces are allowed. Only this is replaced: no Jinja, so a template or a value can
# never run code (R17).
VARIABLE = re.compile(r"\{\{\s*(\w+)\s*\}\}")

# Several models refuse a conversation in which no user has said anything.
START = "Follow your instructions."


@dataclass(frozen=True)
class Prompt:
    """One version of a stored prompt. The names match the columns."""

    prompt_id: int
    name: str
    version: int
    template: str
    variables: dict[str, Any]  # a JSON schema
    default_model: str | None


class PromptStore:
    """Looks prompts up in memory first, then in Postgres. It works like KeyStore."""

    def __init__(self, db: asyncpg.Pool) -> None:
        self._db = db
        self._cache: dict[tuple, tuple[float, Prompt]] = {}  # what was asked -> (when, answer)
        self._forgotten_at = 0.0

    def forget(self) -> None:
        self._forgotten_at = time.monotonic()

    async def get(self, caller: Caller, ref: PromptRef) -> Prompt:
        """The version that the caller means. Raises a 404 if there is none."""
        team, name = None, clean_text(ref.id)
        if caller.kind == "eval":
            # Our own evals test the prompts of other teams, and call them "<team>/<prompt>".
            team, _, name = name.rpartition("/")
        label = None if ref.version is not None else clean_text(ref.label or LIVE)
        # As text, because no whole number is too large for that.
        version = None if ref.version is None else str(ref.version)
        question = (caller.team_id, team or None, name, version, label)

        asked_at, prompt = self._cache.get(question, (0.0, None))
        now = time.monotonic()
        if prompt and asked_at > self._forgotten_at and now - asked_at < auth.CACHE_S:
            return prompt
        query = self._db.fetchrow(
            """
            SELECT p.id AS prompt_id, p.name, v.version, v.template, v.variables, v.default_model
            FROM prompts p
            JOIN teams t ON t.id = p.team_id
            JOIN prompt_versions v ON v.prompt_id = p.id
            LEFT JOIN prompt_labels l ON l.version_id = v.id AND l.label = $5
            WHERE CASE WHEN $2::text IS NULL THEN t.id = $1 ELSE t.name = $2 END
              AND p.name = $3 AND (v.version::text = $4 OR l.label = $5)
            """,
            *question,
        )
        try:
            row = await give_up_after(auth.LOOKUP_TIMEOUT_S, query)
        except (OSError, asyncpg.PostgresError, asyncpg.InterfaceError):  # a timeout is an OSError
            if prompt is None:
                raise
            # The database is away, so nobody can have promoted another version either.
            self._cache[question] = (time.monotonic(), prompt)
            return prompt
        if row is None:  # not remembered: it may be created a moment later
            problem = "prompt: this team has no such prompt, or it has no such version or label"
            raise GatewayError("not_found", problem)
        if len(self._cache) >= CACHE_MAX_PROMPTS:
            self._cache.clear()
        prompt = Prompt(**dict(row))
        # With the time from before the query: if a message came meanwhile, this is old already.
        self._cache[question] = (now, prompt)
        return prompt


async def use_prompt(store: PromptStore, call: Call) -> None:
    """Put the prompt that the request names in front of its messages."""
    req = call.req
    if req.prompt.version is not None and req.prompt.label is not None:
        raise GatewayError("invalid_request", "prompt: send a version or a label, not both")
    prompt = await store.get(call.caller, req.prompt)
    call.prompt_id = prompt.prompt_id
    call.trace.prompt_version = f"{prompt.name}@{prompt.version}"
    text = fill(prompt, req.prompt.variables)
    req.messages = [
        Message(role="system", content=text),
        *(req.messages or [Message(role="user", content=START)]),
    ]
    if prompt.default_model and req.model.lower() in ("", "auto"):
        req.model = prompt.default_model
    # The variables can hold personal data, and the next step hides it only in the messages.
    req.prompt = None


def fill(prompt: Prompt, values: Mapping[str, Any]) -> str:
    """The template with its variables, in one pass, so `{{other}}` inside a value stays as it is.

    Raises a 400 that names the variables that do not fit, but never repeats a value.
    """
    needed = set(VARIABLE.findall(prompt.template)) | set(prompt.variables.get("required", []))
    known = needed | set(prompt.variables.get("properties", {}))
    unknown = values.keys() - known
    problems = {
        "missing": needed - values.keys(),
        "unknown": unknown,
        "wrong": wrong_variables(prompt.variables, values) - unknown,
    }
    found = [f"{what}: {', '.join(sorted(names))}" for what, names in problems.items() if names]
    if found:
        # Redacted, because the unknown names come from the caller.
        raise GatewayError("invalid_request", redact(f"prompt.variables: {'; '.join(found)}")[:500])
    return VARIABLE.sub(lambda match: as_text(values[match[1]]), prompt.template)


def wrong_variables(schema: dict[str, Any], values: Mapping[str, Any]) -> set[str]:
    """The names of the variables whose values break the schema."""
    # With the time limit and the safe patterns of the JSON check: the values are the caller's.
    guard.Deadline.at = time.perf_counter() + guard.CHECK_LIMIT_S
    try:
        errors = guard.SafeValidator(schema, registry=Registry()).iter_errors(values)
        return {
            # A rule for all of them, such as "a or b", names none.
            str(error.absolute_path[0]) if error.absolute_path else "the combination"
            for error in errors
            if error.absolute_path or error.validator not in ("required", "additionalProperties")
        }
    except (guard.TooSlow, Unresolvable, RecursionError):
        problem = "prompt.variables: the schema is too complicated to check them"
        raise GatewayError("invalid_request", problem) from None


def as_text(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


@asynccontextmanager
async def forgetting(redis: Redis, *forget: Callable[[], None]) -> AsyncIterator[None]:
    """Until the gateway stops, call every `forget` when an admin has changed something."""
    task = asyncio.create_task(listen(redis, forget))
    try:
        yield
    finally:
        task.cancel()
        await asyncio.wait([task])


async def listen(redis: Redis, forget: tuple[Callable[[], None], ...]) -> None:
    while True:
        try:
            async with redis.pubsub() as channel:
                await channel.subscribe(CONFIG_CHANNEL)
                # The first message only confirms the subscription, and so does the first one after
                # a lost connection. They count too, because we may have missed something before.
                async for _ in channel.listen():
                    for forget_it in forget:
                        forget_it()
        except (RedisError, OSError) as exc:
            log.warning("Changes arrive late, Redis is away: %s", type(exc).__name__)
        await asyncio.sleep(RETRY_S)
