"""The trace pages for admins: a list with filters, the steps of one session, and one request."""

import json
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse

from common.config import IST
from common.db import give_up_after
from common.errors import GatewayError
from common.pii import redact
from control.dashboard import QUERY_LIMIT_S, templates
from control.login import admin_only

PAGE = 50
STATUSES = ("ok", "error", "partial")

COLUMNS = """
SELECT trace_id, started_at, coalesce(name, 'no team') AS team, session_id, provider, model,
       requested_model, status, http_status, error_code, fallback, cache_hit, latency_ms, cost_inr,
       tokens_in + tokens_out AS tokens, jsonb_array_length(attempts) AS attempts
FROM traces LEFT JOIN teams ON teams.id = team_id"""

# An empty filter arrives as NULL and then matches everything.
LIST = f"""{COLUMNS}
WHERE ($1::text IS NULL OR team_id = (SELECT id FROM teams WHERE name = $1))
  AND ($2::text IS NULL OR status = $2)
  AND ($3::text IS NULL OR provider = $3)
  AND ($4::text IS NULL OR session_id = $4)
  AND ($5::timestamptz IS NULL OR started_at < $5)
ORDER BY started_at DESC LIMIT $6
"""  # noqa: S608 - only our own constant is put in

STEPS = f"""{COLUMNS}
WHERE session_id = $1 ORDER BY started_at LIMIT 500
"""

ONE = """
SELECT traces.*, coalesce(name, 'no team') AS team
FROM traces LEFT JOIN teams ON teams.id = team_id WHERE trace_id = $1
"""


api = APIRouter(dependencies=[Depends(admin_only)], default_response_class=HTMLResponse)


async def ask(request: Request, sql: str, *values: Any) -> list[dict[str, Any]]:
    rows = await give_up_after(QUERY_LIMIT_S + 1, request.app.state.readonly.fetch(sql, *values))
    return [dict(row) | {"started_at": row["started_at"].astimezone(IST)} for row in rows]


def page(request: Request, name: str, **values: Any) -> HTMLResponse:
    # Nobody but the admin's own browser tab should keep these.
    return templates.TemplateResponse(request, name, values, headers={"Cache-Control": "no-store"})


@api.get("/traces")
async def list_traces(
    request: Request,
    team: str = "",
    status: str = "",
    provider: str = "",
    session: str = "",
    before: datetime | None = None,
) -> HTMLResponse:
    filters = {"team": team, "status": status, "provider": provider, "session": session}
    filters = {name: value.replace("\0", "").strip() for name, value in filters.items()}
    filters["session"] = redact(filters["session"])  # this is how it is stored
    if before and before.tzinfo is None:
        before = before.replace(tzinfo=IST)
    # One more than fits, to know whether there are older ones.
    rows = await ask(request, LIST, *[v or None for v in filters.values()], before, PAGE + 1)
    providers = await request.app.state.readonly.fetch("SELECT DISTINCT provider FROM models")
    return page(
        request,
        "traces.html",
        rows=rows[:PAGE],
        older=rows[PAGE - 1]["started_at"].isoformat() if len(rows) > PAGE else None,
        filters=filters,
        statuses=STATUSES,
        providers=sorted(row["provider"] for row in providers),
    )


@api.get("/session")
async def show_session(request: Request, id: str) -> HTMLResponse:
    """The id is in the query, because callers choose it and it may hold a slash."""
    rows = await ask(request, STEPS, id.replace("\0", ""))
    if not rows:
        raise GatewayError("not_found", "There is no trace of this session.")
    return page(request, "session.html", rows=rows, session=id)


@api.get("/traces/{trace_id}")
async def show_trace(request: Request, trace_id: str) -> HTMLResponse:
    rows = await ask(request, ONE, trace_id.replace("\0", ""))
    if not rows:
        raise GatewayError("not_found", "There is no such trace.")
    trace = rows[0]
    attempts = json.loads(trace["attempts"])
    return page(request, "trace.html", t=trace, lanes=timeline(attempts, trace["latency_ms"]))


def timeline(attempts: list[dict[str, Any]], total_ms: float) -> list[dict[str, Any]]:
    """Where each attempt sits, in percent of the request.

    We store how long each one took but not when it began. They never overlap, so one is drawn
    after the other, and the time outside of all attempts shows up as the free rest on the right.
    """
    total_ms = max(total_ms, sum(attempt["latency_ms"] for attempt in attempts)) or 1
    lanes, passed = [], 0.0
    for attempt in attempts:
        lanes.append(
            attempt
            | {
                "left": passed / total_ms * 100,
                "width": attempt["latency_ms"] / total_ms * 100,
            }
        )
        passed += attempt["latency_ms"]
    return lanes
