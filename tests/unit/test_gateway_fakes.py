"""Helpers for the other gateway tests; there are no tests in here."""

import asyncio
from decimal import Decimal

from fastapi import FastAPI
from redis.asyncio import ConnectionPool, Redis
from redis.exceptions import ConnectionError as RedisConnectionError

from common.config import Settings
from common.pricing import ModelInfo
from common.providers.base import FailureKind, ProviderError
from common.schemas import (
    ChatChunk,
    ChatRequest,
    ChunkChoice,
    Delta,
    FunctionDelta,
    ToolCallDelta,
    Usage,
)
from gateway.auth import KeyStore, hash_key
from gateway.main import build_app
from gateway.router import Router

KEY = "tomato-test-key"
AUTH = {"authorization": f"Bearer {KEY}"}
HELLO = [{"role": "user", "content": "hi"}]
TOOL = {"type": "function", "function": {"name": "get_order", "parameters": {"type": "object"}}}

KEY_ROW = {
    "key_id": 7,
    "rpm": 60,
    "team_id": 3,
    "team_name": "support",
    "kind": "normal",
    "routing_policy": "cheapest",
    "budget_inr_month": Decimal("50"),
    "budget_tokens_month": None,
    "blocked_topics": [],
    "cache_enabled": True,
    "cache_threshold": 0.95,
    "cache_ttl_s": 3600,
}


def model(name: str, **changes) -> ModelInfo:
    """A model called "provider/name" that can do everything and costs ₹1 and ₹2 per token."""
    provider, _, short = name.partition("/")
    facts = {
        "id": name,
        "provider": provider,
        "provider_model": short,
        "inr_per_1m_in": Decimal(1_000_000),
        "inr_per_1m_out": Decimal(2_000_000),
        "quality_score": 0.5,
        "supports_tools": True,
        "supports_json": True,
        "context_tokens": 100_000,
    }
    return ModelInfo(**{**facts, **changes})


# ---------------------------------------------------------------- what a provider can do


def say(content: str, finish: str | None = None) -> ChatChunk:
    choice = ChunkChoice(delta=Delta(content=content), finish_reason=finish)
    return ChatChunk(id="c", model="m", choices=[choice])


def call_tool(arguments: str) -> ChatChunk:
    delta = ToolCallDelta(
        index=0,
        id="call_1",
        type="function",
        function=FunctionDelta(name="get_order", arguments=arguments),
    )
    choice = ChunkChoice(delta=Delta(tool_calls=[delta]), finish_reason="tool_calls")
    return ChatChunk(id="c", model="m", choices=[choice])


def count(prompt: int, completion: int) -> ChatChunk:
    usage = Usage(
        prompt_tokens=prompt, completion_tokens=completion, total_tokens=prompt + completion
    )
    return ChatChunk(id="c", model="m", usage=usage)


def fail(kind: FailureKind, **details) -> ProviderError:
    return ProviderError(kind, "fake", f"it was {kind}", **details)


WORKS = [say("hel"), say("lo", "stop"), count(10, 5)]
# As measured: hidden reasoning used up max_tokens=10, and the status was 200.
EMPTY = [say("", "length"), count(80, 10)]


class FakeAdapter:
    """Plays a list of steps for every call: a chunk is sent, an error raised, a number waited.

    With `by_model`, each of the provider's models has a list of its own.
    """

    def __init__(self, name: str, *steps, models=(), by_model: dict[str, list] | None = None):
        self.name = name
        self.models = models
        self.steps = steps
        self.by_model = by_model or {}
        self.requests: list[ChatRequest] = []
        self.closed = 0  # how many of its streams have ended, whatever the reason

    async def complete(self, req: ChatRequest):
        raise AssertionError("the gateway only uses stream()")

    async def stream(self, req: ChatRequest):
        self.requests.append(req)
        try:
            for step in self.by_model.get(req.model, self.steps):
                if isinstance(step, Exception):
                    raise step
                if isinstance(step, int | float):
                    await asyncio.sleep(step)
                else:
                    yield step.model_copy(deep=True)
        finally:
            self.closed += 1


# ---------------------------------------------------------------- the app around it


class FakeDb:
    """Knows one key, and remembers what was inserted."""

    def __init__(self) -> None:
        self.keys = {hash_key(KEY): KEY_ROW}
        self.lookups = 0
        self.inserted: list[tuple] = []

    async def fetchrow(self, _sql: str, key_hash: str):
        self.lookups += 1
        row = self.keys.get(key_hash)
        return row and {"routes": None, **row}  # Postgres says NULL for a team without routes

    async def execute(self, _sql: str, *values) -> None:
        self.inserted.append(values)


class NoConnections(ConnectionPool):
    async def get_connection(self, *_args, **_options):
        raise RedisConnectionError


def redis_away() -> Redis:
    """A real client whose server cannot be reached. Unit tests have no Redis, and the gateway must
    work without one. What it does with Redis is tested in tests/integration."""
    return Redis(connection_pool=NoConnections())


def make_router(
    *adapters: FakeAdapter,
    models: list[ModelInfo] | None = None,
    redis: Redis | None = None,
    free_tier_limits: bool = True,
) -> Router:
    """Unless told otherwise, every adapter serves one model called "<provider>/one"."""
    models = models or [model(f"{adapter.name}/one") for adapter in adapters]
    by_name = {adapter.name: adapter for adapter in adapters}
    return Router({m.id: m for m in models}, by_name, redis or redis_away(), free_tier_limits)


def make_app(router: Router, *, hooks: bool = True, redis: Redis | None = None) -> FastAPI:
    """The real app, without its start-up code, which needs Postgres and Redis."""
    settings = Settings(tomato_eval_hooks=hooks)
    app = build_app(settings)
    app.state.settings = settings
    app.state.db = FakeDb()
    app.state.redis = redis or redis_away()
    app.state.keys = KeyStore(app.state.db)
    app.state.router = router
    return app
