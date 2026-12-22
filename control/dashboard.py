"""The public dashboard. It shows totals only: never a message, a key, a session or a trace id."""

import asyncio
import logging
import math
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import asyncpg
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from redis.asyncio import Redis

from common.config import IST, Settings
from common.db import give_up_after, redis_or_none
from common.trace import TRACE_STREAM
from gateway.flusher import dropped_key

log = logging.getLogger(__name__)

# All viewers share one set of figures for this long, so a hundred open pages cost as much as one.
# With 10 s between two refreshes and 1 s in the trace worker, a request shows up within 15 s.
FRESH_S = 3
# Postgres stops a query after this time (see open_readonly), and we stop waiting a little later.
QUERY_LIMIT_S = 3
TOP_TEAMS = 10


@dataclass(frozen=True)
class Window:
    name: str
    title: str
    length: timedelta
    bar: timedelta  # what one bar of the chart covers


WINDOWS = {
    "1h": Window("1h", "Last hour", timedelta(hours=1), timedelta(minutes=1)),
    "24h": Window("24h", "Last 24 hours", timedelta(hours=24), timedelta(minutes=30)),
}

# Evals send many odd requests on purpose, so they are left out of every figure (R28).
NO_EVALS = """
(team_id IS NULL OR team_id <> ALL (ARRAY(SELECT id FROM teams WHERE kind = 'eval')))
"""

# What became of a request. Only `failed` counts for the error rate: a request that we refuse, for
# example with a 429, is a decision, and a caller who hangs up is not our failure either. But a 429
# after we asked providers means that all of them turned us away, and that is a failure.
RESULT = """
CASE WHEN status = 'ok' THEN 'answered'
     WHEN error_code = 'client_disconnected' THEN 'left'
     WHEN status = 'partial' OR http_status >= 500 OR error_code = 'schema_validation_failed'
          OR (http_status = 429 AND attempts <> '[]')
     THEN 'failed'
     ELSE 'refused' END
"""

BARS = f"""
SELECT date_bin($2, started_at, $3) AS starts, {RESULT} AS result, count(*) AS requests,
       count(*) FILTER (WHERE fallback) AS fallbacks, count(*) FILTER (WHERE cache_hit) AS hits
FROM traces WHERE started_at >= $1 AND {NO_EVALS}
GROUP BY 1, 2
"""  # noqa: S608 - only our own constants are put in

# Times are those of complete answers. A refusal takes a millisecond and would hide slow answers.
TIMES = f"""
SELECT percentile_cont(ARRAY[0.5, 0.95]) WITHIN GROUP (ORDER BY latency_ms) AS latency,
       percentile_cont(ARRAY[0.5, 0.95]) WITHIN GROUP (ORDER BY ttfb_ms) AS first_byte,
       percentile_cont(ARRAY[0.5, 0.95]) WITHIN GROUP (ORDER BY overhead_ms) AS overhead
FROM traces WHERE started_at >= $1 AND status = 'ok' AND {NO_EVALS}
"""  # noqa: S608

# From the attempts, because the provider that failed is not the one that answered in the end.
# Left out: failures that a chaos test asked for, callers who hung up, and requests that were wrong.
MODELS = f"""
SELECT attempt ->> 'provider' AS provider, attempt ->> 'model' AS model,
       count(*) AS calls, count(*) FILTER (WHERE attempt ->> 'outcome' = 'ok') AS answers
FROM traces, jsonb_array_elements(attempts) AS attempt
WHERE started_at >= $1 AND {NO_EVALS}
  AND attempt ->> 'outcome' NOT IN ('chaos', 'cancelled', 'client_error')
GROUP BY 1, 2
"""  # noqa: S608

CATALOG = "SELECT id, provider, rpd_limit FROM models WHERE enabled AND listed ORDER BY id"

SPEND = """
SELECT coalesce(name, 'deleted team') AS team, kind, budget_inr_month AS budget, today, month
FROM (
    SELECT team_id, sum(cost_inr) AS month,
           coalesce(sum(cost_inr) FILTER (WHERE started_at >= $2), 0) AS today
    FROM traces WHERE started_at >= $1 AND team_id IS NOT NULL GROUP BY team_id
) AS spent LEFT JOIN teams ON teams.id = team_id
ORDER BY month DESC, today DESC, team_id
"""


@dataclass
class Figures:
    """Everything the page shows. None means that the store behind it did not answer."""

    window: Window
    made_at: datetime
    totals: dict[str, Any] | None = None
    times: dict[str, list[float | None]] | None = None  # p50 and p95 of each kind
    chart: dict[str, Any] | None = None
    spend: dict[str, Any] | None = None
    models: list[dict[str, Any]] | None = None
    breakers: dict[str, str] | None = None
    waiting: int | None = None  # events in the stream that are not in Postgres yet
    dropped: int | None = None  # events lost today


@dataclass
class Dashboard:
    """The figures of both windows, kept for a few seconds."""

    db: asyncpg.Pool
    redis: Redis
    settings: Settings
    _kept: dict[str, tuple[float, Figures]] = field(default_factory=dict)
    _locks: dict[str, asyncio.Lock] = field(
        default_factory=lambda: {name: asyncio.Lock() for name in WINDOWS}
    )

    async def figures(self, name: str) -> Figures:
        async with self._locks[name]:  # whoever comes second gets what the first one fetched
            made_at, figures = self._kept.get(name, (-math.inf, None))
            if time.monotonic() - made_at > FRESH_S:
                figures = await self.collect(WINDOWS[name], datetime.now(IST))
                self._kept[name] = time.monotonic(), figures
            return figures

    async def collect(self, window: Window, now: datetime) -> Figures:
        """Ask both stores. Each part that fails is missing on the page, and the rest is there."""
        since = now - window.length
        today = now.replace(hour=0, minute=0, second=0, microsecond=0)  # `now` is Indian time
        bars, times, calls, catalog, spend = await asyncio.gather(
            self._ask(BARS, since, window.bar, today),
            self._ask(TIMES, since),
            self._ask(MODELS, since),
            self._ask(CATALOG),
            self._ask(SPEND, today.replace(day=1), today),
        )
        figures = Figures(window, now)
        if bars is not None:
            figures.totals = summary(bars, window)
            figures.chart = chart(bars, window, since, now, today)
        if times is not None:
            # Postgres says NULL when there was no answer at all.
            figures.times = {name: both or [None, None] for name, both in times[0].items()}
        if spend is not None:
            figures.spend = top_teams(spend)
        providers = sorted({row["provider"] for row in catalog or []})
        ids = [row["id"] for row in catalog or []]
        seen = await self._ask_redis(providers, ids)
        if seen:
            figures.waiting, figures.dropped = seen["waiting"], seen["dropped"]
        if seen and catalog is not None:
            figures.breakers = seen["breakers"]
        if calls is not None and catalog is not None:
            limited = self.settings.free_tier_limits
            used = (seen["used"] if seen else {}) if limited else None
            figures.models = model_rows(calls, catalog, used)
        return figures

    async def _ask(self, sql: str, *values: Any) -> list[asyncpg.Record] | None:
        try:
            return await give_up_after(QUERY_LIMIT_S + 1, self.db.fetch(sql, *values))
        except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError) as exc:
            log.warning("The dashboard goes on without Postgres: %s", type(exc).__name__)
            return None

    async def _ask_redis(self, providers: list[str], models: list[str]) -> dict[str, Any] | None:
        async with self.redis.pipeline(transaction=False) as pipe:
            pipe.time()
            pipe.xlen(TRACE_STREAM)
            pipe.get(dropped_key())
            # The shared breaker only. Those of single teams hold nothing but their chaos tests.
            for provider in providers:
                pipe.hmget(f"cb:{provider}", "state", "until")
            for model in models:
                pipe.hgetall(f"quota:{model}:day")
            answers = await redis_or_none(pipe.execute())
        if answers is None:
            return None
        (seconds, _), waiting, dropped, *rest = answers
        states, slices = rest[: len(providers)], rest[len(providers) :]
        return {
            "waiting": waiting,
            "dropped": int(dropped or 0),
            "breakers": {
                provider: breaker_state(state, until, seconds)
                for provider, (state, until) in zip(providers, states, strict=True)
            },
            "used": {
                model: requests_today(hours, seconds)
                for model, hours in zip(models, slices, strict=True)
            },
        }


# --- From rows to what the page shows ---------------------------------------------------------


def breaker_state(state: str | None, until: str | None, now: float) -> str:
    """The same rules as LOOK in gateway/breaker.py."""
    if not state:
        return "closed"
    if now >= float(until):
        return "due"
    return state


def requests_today(hours: dict[str, str], now: float) -> int:
    """Requests of the last 24 hours. An hour counts until all of it is too old, as in QUOTA of
    gateway/breaker.py, which also deletes the old ones, but only when a request comes in."""
    return sum(
        int(requests) for hour, requests in hours.items() if (int(hour) + 1) * 3600 + 86400 > now
    )


def share(part: int, whole: int) -> float | None:
    return part / whole if whole else None


def summary(bars: list[asyncpg.Record], window: Window) -> dict[str, Any]:
    results = {"answered": 0, "failed": 0, "refused": 0, "left": 0}
    for row in bars:
        results[row["result"]] += row["requests"]
    requests = sum(results.values())
    hits = sum(row["hits"] for row in bars)
    return results | {
        "requests": requests,
        "per_minute": requests / (window.length / timedelta(minutes=1)),
        "error_rate": share(results["failed"], results["answered"] + results["failed"]),
        "fallbacks": sum(row["fallbacks"] for row in bars),
        "cache_hits": hits,
        "cache_rate": share(hits, results["answered"]),
    }


def model_rows(
    calls: list[asyncpg.Record], catalog: list[asyncpg.Record], used: dict[str, int] | None
) -> list[dict[str, Any]]:
    """Every model of the catalog, and those that have left it but still answered.

    `used` is None when nobody counts the quota, and empty when Redis is away.
    """
    by_model = {row["model"]: row for row in calls}
    limits = {row["id"]: row["rpd_limit"] for row in catalog}
    provider_of = {row["id"]: row["provider"] for row in catalog}
    provider_of |= {row["model"]: row["provider"] for row in calls}
    all_answers = sum(row["answers"] for row in calls)
    rows = []
    for model, provider in provider_of.items():
        made = by_model.get(model)
        limit = limits.get(model)
        if limit is None or used is None:
            left = "no limit"
        elif model in used:
            left = f"{max(0, limit - used[model]):,} of {limit:,}"
        else:
            left = None
        rows.append(
            {
                "provider": provider,
                "model": model.removeprefix(f"{provider}/"),
                "calls": made["calls"] if made else 0,
                "share": share(made["answers"], all_answers) if made else None,
                "error_rate": share(made["calls"] - made["answers"], made["calls"])
                if made
                else None,
                "left": left,
            }
        )
    return sorted(rows, key=lambda row: (-row["calls"], row["provider"], row["model"]))


def top_teams(rows: list[asyncpg.Record]) -> dict[str, Any]:
    """The teams that spent most this month. The public test hook makes hundreds of small ones."""
    evals = [row for row in rows if row["kind"] == "eval"]
    teams = [row for row in rows if row["kind"] != "eval"]

    def add_up(some: list[asyncpg.Record]) -> dict[str, Any]:
        return {
            "teams": len(some),
            "today": sum((row["today"] for row in some), Decimal(0)),
            "month": sum((row["month"] for row in some), Decimal(0)),
        }

    return {
        "top": [
            dict(row) | {"used": float(row["month"] / row["budget"]) if row["budget"] else None}
            for row in teams[:TOP_TEAMS]
        ],
        "others": add_up(teams[TOP_TEAMS:]),
        "all": add_up(teams),
        "evals": add_up(evals),
    }


def round_up(number: int) -> int:
    """The next even number of the kind 2, 10, 20, 50, 100: the top of the chart's scale."""
    for exponent in range(1, 20):
        for step in (0.2, 0.5, 1):
            top = round(step * 10**exponent)
            if top >= number and top % 2 == 0:
                return top
    return number


def chart(
    rows: list[asyncpg.Record], window: Window, since: datetime, now: datetime, today: datetime
) -> dict[str, Any]:
    """Bars for the template. Across, everything is in percent, so the chart fits every screen while
    its text keeps its size. The first and the last bar cover only a part of their time."""
    counts: dict[tuple[datetime, str], int] = {}
    for row in rows:
        # Three colours are easy to tell apart, so callers who hung up share one with the refused.
        result = "refused" if row["result"] == "left" else row["result"]
        key = (row["starts"].astimezone(IST), result)
        counts[key] = counts.get(key, 0) + row["requests"]
    first = today + (since - today) // window.bar * window.bar
    bars = []
    while first <= now:
        parts = {name: counts.get((first, name), 0) for name in ("answered", "refused", "failed")}
        bars.append({"starts": first, "ends": first + window.bar, "parts": parts})
        first += window.bar
    top = round_up(max(sum(bar["parts"].values()) for bar in bars))
    return {"bars": bars, "top": top, "width": 100 / len(bars)}


# --- The page ---------------------------------------------------------------------------------


def percent(value: float | None) -> str:
    if value is None:
        return "–"  # noqa: RUF001 - a dash for "no value"
    digits = 1 if 0 < value < 0.1 else 0
    return f"{value * 100:.{digits}f}%"


def duration(ms: float | None) -> str:
    if ms is None:
        return "–"  # noqa: RUF001 - a dash for "no value"
    if ms < 10:
        return f"{ms:.1f} ms"
    return f"{ms:.0f} ms" if ms < 1000 else f"{ms / 1000:.1f} s"


def rupees(amount: Decimal) -> str:
    """Two places, but more for the tiny sums that single requests cost."""
    return f"₹{amount:,.4f}" if 0 < amount < 1 else f"₹{amount:,.2f}"


templates = Jinja2Templates(Path(__file__).parent / "templates")
templates.env.filters |= {"percent": percent, "duration": duration, "rupees": rupees}

api = APIRouter()


async def open_readonly(settings: Settings) -> asyncpg.Pool:
    """Connections for pages that only show things. None is opened before a page needs it, so the
    service starts without them too."""
    return await asyncpg.create_pool(
        settings.readonly_database_url or settings.database_url,
        min_size=0,
        max_size=5,  # one page asks five queries at once
        timeout=QUERY_LIMIT_S,
        server_settings={
            "default_transaction_read_only": "on",
            "statement_timeout": f"{QUERY_LIMIT_S}s",
            # Compiling a query takes longer than it saves with so few rows.
            "jit": "off",
            # Enough to sort 200,000 times in memory instead of on the disk.
            "work_mem": "16MB",
        },
    )


@api.get("/", response_class=HTMLResponse)
@api.get("/dashboard", response_class=HTMLResponse)
async def show(request: Request, window: str = "1h") -> HTMLResponse:
    figures = await request.app.state.dashboard.figures(window if window in WINDOWS else "1h")
    return templates.TemplateResponse(
        request, "dashboard.html", {"f": figures, "windows": WINDOWS.values()}
    )
