"""Who is calling: from the key in the Authorization header to a team and its settings."""

import hashlib
import time
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import asyncpg

from common.db import give_up_after
from common.errors import GatewayError

# How long a revoked key or an old setting can still be in use.
CACHE_S = 30
LOOKUP_TIMEOUT_S = 2
# Far more keys than we expect. It only stops the cache from growing for ever.
CACHE_MAX_KEYS = 10_000


@dataclass(frozen=True)
class Route:
    """A named way to pick a model."""

    policy: str
    models: list[str]  # the only ones that may answer. Empty means all
    # The A/B test, see gateway/experiments.py: {"model", "share", ...}
    ab_split: dict[str, Any] | None = None
    # This share of the requests also goes to this model, whose answers nobody sees.
    shadow_model: str | None = None
    shadow_rate: float = 0
    # Asked before all others, whatever the policy says. Only arm B of an A/B test has one.
    first: str | None = None


# Every team can ask for a policy by its name. A route of its own with the same name goes first.
BUILT_IN_ROUTES = {policy: Route(policy, []) for policy in ("cheapest", "fastest", "best")}


@dataclass(frozen=True)
class Caller:
    """A key and its team. The names match the columns; the first two fields belong to the key."""

    key_id: int
    rpm: int
    team_id: int
    team_name: str
    kind: str
    routing_policy: str
    budget_inr_month: Decimal | None  # None means no cap, 0 means block everything
    budget_tokens_month: int | None
    blocked_topics: list[str]
    cache_enabled: bool
    cache_threshold: float
    cache_ttl_s: int
    routes: dict[str, Route] = field(default_factory=BUILT_IN_ROUTES.copy)


def hash_key(key: str) -> str:
    """Only this is stored. Keys are long random strings, so a plain fast hash is safe here."""
    return hashlib.sha256(key.encode()).hexdigest()


class KeyStore:
    """Looks keys up in memory first, then in Postgres."""

    def __init__(self, db: asyncpg.Pool) -> None:
        self._db = db
        self._cache: dict[str, tuple[float, Caller]] = {}  # hash -> (when we asked, caller)
        self._forgotten_at = 0.0

    def forget(self) -> None:
        """Ask Postgres again for every key. The old answers stay for when it is away."""
        self._forgotten_at = time.monotonic()

    async def caller(self, authorization: str | None) -> Caller:
        """The caller behind an Authorization header. Raises a 401 for anyone else."""
        scheme, _, key = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not key.strip():
            raise GatewayError(
                "invalid_api_key", "No API key. Send it as `Authorization: Bearer <key>`."
            )
        key_hash = hash_key(key.strip())
        asked_at, caller = self._cache.get(key_hash, (0.0, None))
        now = time.monotonic()
        if caller and asked_at > self._forgotten_at and now - asked_at < CACHE_S:
            return caller

        query = self._db.fetchrow(
            """
            SELECT k.id AS key_id, k.rpm, t.id AS team_id, t.name AS team_name, t.kind,
                   t.routing_policy, t.budget_inr_month, t.budget_tokens_month, t.blocked_topics,
                   t.cache_enabled, t.cache_threshold, t.cache_ttl_s,
                   (SELECT jsonb_object_agg(r.name, jsonb_build_array(
                        r.policy, r.candidate_models, r.ab_split, r.shadow_model, r.shadow_rate))
                    FROM routes r WHERE r.team_id = t.id) AS routes
            FROM api_keys k JOIN teams t ON t.id = k.team_id
            WHERE k.key_hash = $1 AND k.revoked_at IS NULL
            """,
            key_hash,
        )
        try:
            row = await give_up_after(LOOKUP_TIMEOUT_S, query)
        except (OSError, asyncpg.PostgresError, asyncpg.InterfaceError):  # a timeout is an OSError
            if caller is None:
                raise
            # The database is away, but this key was good a moment ago. Without Postgres a
            # revoked key works on; the alternative is that nobody gets an answer.
            self._cache[key_hash] = (time.monotonic(), caller)
            return caller
        if row is None:
            # Not remembered: the key may be created a moment later, and random keys sent by a
            # stranger would fill the memory.
            raise GatewayError("invalid_api_key", "This API key is unknown or was revoked.")
        if len(self._cache) >= CACHE_MAX_KEYS:
            self._cache.clear()
        own = {name: Route(*route) for name, route in (row["routes"] or {}).items()}
        caller = Caller(**{**dict(row), "routes": BUILT_IN_ROUTES | own})
        # With the time from before the query: if forget() ran meanwhile, this is old already.
        self._cache[key_hash] = (now, caller)
        return caller
