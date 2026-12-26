"""Read-only questions about the platform, for Claude and other MCP clients.

"Which team spent the most yesterday?" becomes a call of spend_by_team("yesterday").
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date, datetime, time, timedelta
from secrets import compare_digest
from typing import Any

import asyncpg
from fastapi import FastAPI
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError  # the client may read its text
from mcp.server.transport_security import TransportSecuritySettings
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from common.config import IST
from common.service import create_app
from control.dashboard import NO_EVALS, RESULT, open_readonly
from control.evals import GRID, RUNS
from gateway.prompts import LIVE

MAX_ROWS = 50
MAX_HOURS = 35 * 24  # traces are kept for 35 days

SPEND = """
SELECT coalesce(t.name, 'no team') AS team, sum(r.cost_inr) AS inr, count(*) AS requests,
       sum(r.tokens_in) AS tokens_in, sum(r.tokens_out) AS tokens_out
FROM traces r LEFT JOIN teams t ON t.id = r.team_id
WHERE r.started_at >= $1 AND r.started_at < $2
GROUP BY t.name ORDER BY inr DESC, requests DESC LIMIT $3
"""

# The same rules as on the dashboard, so both always show the same numbers.
HEALTH = f"""
SELECT count(*) AS requests,
       count(*) FILTER (WHERE result = 'answered') AS answered,
       count(*) FILTER (WHERE result = 'failed') AS failed,
       count(*) FILTER (WHERE result = 'refused') AS refused,
       count(*) FILTER (WHERE fallback) AS saved_by_fallback,
       count(*) FILTER (WHERE cache_hit) AS cache_hits,
       percentile_cont(ARRAY[0.5, 0.95]) WITHIN GROUP (ORDER BY latency_ms)
           FILTER (WHERE result = 'answered') AS latency
FROM (SELECT *, {RESULT} AS result FROM traces
      WHERE started_at >= $1 AND {NO_EVALS}
        AND ($2::text IS NULL OR team_id = (SELECT id FROM teams WHERE name = $2))) AS r
"""  # noqa: S608 - only our own constants are put in

PROMPT = """
SELECT t.name AS team, p.name, v.version, v.template, v.default_model
FROM prompts p
JOIN teams t ON t.id = p.team_id
JOIN prompt_labels l ON l.prompt_id = p.id AND l.label = $2
JOIN prompt_versions v ON v.id = l.version_id
WHERE p.name = $1 ORDER BY t.name
"""


def create_server(db: asyncpg.Pool) -> MCPServer:
    """The tools. Their docstrings are what a model reads to choose one."""
    server = MCPServer(
        "tomato-ai-platform",
        instructions="Figures of Tomato's AI platform. Days are Indian days, money is in rupees.",
    )

    @server.tool()
    async def spend_by_team(first_day: str = "today", last_day: str = "") -> dict[str, Any]:
        """What each team spent on AI models, the largest first.

        A day is "today", "yesterday" or a date such as 2026-12-22. Without last_day it is one day.
        """
        first = as_day(first_day)
        last = as_day(last_day) if last_day else first
        if last < first:
            raise ToolError("last_day is before first_day")
        rows = await db.fetch(SPEND, midnight(first), midnight(last + timedelta(days=1)), MAX_ROWS)
        teams = [dict(row) | {"inr": rupees(row["inr"])} for row in rows]
        return {"first_day": f"{first}", "last_day": f"{last}", "teams": teams}

    @server.tool()
    async def health(hours: int = 24, team: str = "") -> dict[str, Any]:
        """Requests, error rate, latency, fallbacks and cache hit rate of the last hours, for one
        team or for all. A refused request, such as one over its limit, is not an error."""
        if not 1 <= hours <= MAX_HOURS:
            raise ToolError(f"hours must be between 1 and {MAX_HOURS}")
        if team and not await db.fetchval("SELECT 1 FROM teams WHERE name = $1", clean(team)):
            raise ToolError("There is no team of this name.")
        since = datetime.now(IST) - timedelta(hours=hours)
        row = dict(await db.fetchrow(HEALTH, since, clean(team) or None))
        p50, p95 = row.pop("latency") or (None, None)
        done = row["answered"] + row["failed"]
        return row | {
            "error_rate_percent": percent(row["failed"], done),
            "cache_hit_rate_percent": percent(row["cache_hits"], row["answered"]),
            "latency_p50_ms": p50 and round(p50),
            "latency_p95_ms": p95 and round(p95),
        }

    @server.tool()
    async def live_prompt(name: str) -> list[dict[str, Any]]:
        """The version and the text of a stored prompt that apps get now, for each team with a
        prompt of this name."""
        rows = await db.fetch(PROMPT, clean(name), LIVE)
        if not rows:
            raise ToolError("No prompt of this name is live.")
        return [dict(row) for row in rows]

    @server.tool()
    async def eval_summary(run_id: int = 0) -> dict[str, Any]:
        """Accuracy, latency and price of each prompt version and model in an eval run. Without a
        run_id it is the latest run."""
        run = await db.fetchrow(
            f"{RUNS} WHERE r.id = $2 OR $2 = 0 ORDER BY r.id DESC LIMIT 1", LIVE, run_id
        )
        if not run:
            raise ToolError("There is no such eval run.")
        return {
            "run_id": run["id"],
            "prompt": run["prompt"],
            "dataset": run["dataset"],
            "status": run["status"],
            "live_version": run["live"],
            "results": [
                {
                    "version": cell["version"],
                    "model": cell["model"],
                    "answers": cell["answers"],
                    "accuracy_percent": percent(cell["accuracy"], 1),
                    "latency_p50_ms": round(cell["latency"][0]),
                    "latency_p95_ms": round(cell["latency"][1]),
                    "inr_per_100": rupees(cell["cost_100"]),
                }
                for cell in await db.fetch(GRID, run["id"])
            ],
        }

    return server


def as_day(text: str) -> date:
    today = datetime.now(IST).date()
    text = text.strip().lower()
    if text in ("today", "yesterday"):
        return today - timedelta(days=text == "yesterday")
    try:
        day = date.fromisoformat(text)
    except ValueError:
        raise ToolError('A day is "today", "yesterday" or a date such as 2026-12-22.') from None
    # Far beyond what is stored, and the calendar of Python ends in the year 9999.
    return min(max(day, date(2026, 1, 1)), today)


def midnight(day: date) -> datetime:
    return datetime.combine(day, time(), IST)


def rupees(amount: Any) -> float:
    return round(float(amount or 0), 4)


def percent(part: Any, whole: Any) -> float | None:
    """None when there is nothing to divide by: no requests is not the same as no errors."""
    return round(100 * float(part) / float(whole), 1) if whole else None


def clean(text: str) -> str:
    return text.replace("\0", "")  # Postgres refuses it


class TokenOnly:
    """Lets only requests with one of our tokens through. Without any in the settings, none."""

    def __init__(self, app: ASGIApp, *tokens: str) -> None:
        self._app = app
        self._wanted = [f"Bearer {token}".encode() for token in tokens if token]

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        given = Headers(scope=scope).get("authorization", "").encode()
        if any(compare_digest(given, wanted) for wanted in self._wanted):
            return await self._app(scope, receive, send)
        answer = JSONResponse(
            {"error": "Send the token of this server as `Authorization: Bearer <token>`."},
            status_code=401,
            headers={"WWW-Authenticate": "Bearer"},
        )
        await answer(scope, receive, send)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = app.state.settings
    async with await open_readonly(settings) as db:
        server = create_server(db)
        mcp_app = server.streamable_http_app(
            # Every question stands alone, so nothing has to be remembered between two of them.
            stateless_http=True,
            json_response=True,
            # That protection is for servers without a login. Ours asks for a token, and it would
            # need to know the public address of every place it runs at.
            transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        )
        # The viewer may come in too, because every tool here only reads.
        tokens = [s.get_secret_value() for s in (settings.mcp_token, settings.viewer_password)]
        app.mount("/", TokenOnly(mcp_app, *tokens))
        async with server.session_manager.run():
            yield


app = create_app("mcp_server", lifespan)
