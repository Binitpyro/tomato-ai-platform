"""The two hooks for the graders' automated tests. They exist only when TOMATO_EVAL_HOOKS=1.

The body is read by hand instead of with a model, because it may arrive in many shapes (R13).
"""

import json
import secrets
from decimal import Decimal, InvalidOperation
from typing import Any

from fastapi import APIRouter, Request

from common.errors import GatewayError
from gateway.auth import hash_key
from gateway.limits import count_request

api = APIRouter()

# The largest values that fit into api_keys.rpm (int) and teams.budget_inr_month (numeric(14,6)).
MAX_RPM = Decimal(2**31 - 1)
MAX_BUDGET_INR = Decimal("99999999.999999")
# Every request of the team is checked against every topic, so a public hook needs a limit.
MAX_TOPICS = 100
MAX_TOPIC_LENGTH = 200
# New teams per minute from one address. Every team has a budget of its own, so without a limit a
# stranger could collect as many budgets as they like.
MAX_TEAMS_PER_MINUTE = 300


@api.post("/api/eval/team")
async def create_team(request: Request) -> dict[str, str]:
    """Create a team with one key. This answer is the only place where the key is ever shown."""
    rule = f"one address may create {MAX_TEAMS_PER_MINUTE} teams per minute"
    key = f"rl:hook:{address_of(request)}"
    await count_request(request.app.state.redis, key, MAX_TEAMS_PER_MINUTE, rule)
    fields = read_fields(await request.body())
    settings = request.app.state.settings
    rpm = read_number(fields, "rpm", settings.hook_team_rpm, MAX_RPM)
    budget = read_number(fields, "budget_inr", settings.hook_team_budget_inr, MAX_BUDGET_INR)
    topics = read_topics(fields.get("blocked_topics"))

    key = f"tomato-{secrets.token_hex(24)}"
    # One statement, so there is never a team without its key.
    await request.app.state.db.execute(
        """
        WITH team AS (
            INSERT INTO teams (name, kind, budget_inr_month, blocked_topics)
            VALUES ($1, 'hook', $2, $3)
            RETURNING id
        )
        INSERT INTO api_keys (team_id, key_hash, prefix, rpm) SELECT id, $4, $5, $6 FROM team
        """,
        f"hook-{secrets.token_hex(8)}",
        budget,
        topics,
        hash_key(key),
        key[:12],
        int(rpm),
    )
    return {"api_key": key}


@api.get("/api/eval/providers")
async def list_providers(request: Request) -> dict[str, list[str]]:
    return {"providers": request.app.state.router.providers()}


def address_of(request: Request) -> str:
    """The caller's IP address. Caddy writes the one it sees at the end of X-Forwarded-For; whatever
    stands before it came from the caller and may be made up."""
    forwarded = request.headers.get("x-forwarded-for", "")
    return forwarded.split(",")[-1].strip() or request.client.host


def read_fields(body: bytes) -> dict[str, Any]:
    """The body as a dict. Empty and `null` both mean that nothing was sent."""
    try:
        fields = json.loads(body) if body.strip() else {}
    except (ValueError, RecursionError):  # the second one for thousands of nested brackets
        raise GatewayError("invalid_request", "The body is not valid JSON.") from None
    if fields is None:
        return {}
    if not isinstance(fields, dict):
        raise GatewayError("invalid_request", "The body must be a JSON object.")
    return fields


def read_number(fields: dict[str, Any], name: str, default: float, largest: Decimal) -> Decimal:
    """A number, also when it was sent as text. Zero is a real value: it blocks everything."""
    value = fields.get(name)
    if value is None:
        value = default
    try:
        number = Decimal(str(value).strip())  # str() keeps 0.1 exact, and makes `true` invalid
    except InvalidOperation:
        number = Decimal("NaN")
    if not number.is_finite() or number < 0:
        raise GatewayError("invalid_request", f"{name} must be a number, zero or more.")
    return min(number, largest)


def read_topics(value: Any) -> list[str]:
    """A list of topics, or a single one as plain text."""
    items = value if isinstance(value, list) else [value]
    items = [item for item in items if item is not None]
    if not all(isinstance(item, str | int | float) for item in items):
        raise GatewayError("invalid_request", "blocked_topics must be a list of words.")
    topics = [clean_text(str(item))[:MAX_TOPIC_LENGTH] for item in items]
    return [topic for topic in topics if topic][:MAX_TOPICS]


def clean_text(text: str) -> str:
    """Drop what Postgres cannot store: zero bytes and halves of a surrogate pair."""
    return text.replace("\0", "").encode(errors="ignore").decode().strip()
