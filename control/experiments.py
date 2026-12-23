"""A/B tests and shadow traffic for admins: start them, stop them, and read who did better.

gateway/experiments.py sends the traffic. The arithmetic is the usual one for comparing two shares:
Wilson's interval for one share, and Newcombe's for the difference of two.
"""

import math
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import Field, ValidationError

from common.config import IST
from common.errors import GatewayError
from common.pricing import load_catalog
from control.dashboard import share
from control.forms import read_form
from control.login import admin_only
from control.prompts import CHANGE, Id
from control.teams import Body, Refused, change, first, problems_of, refused, rows_of
from control.traces import page

# 95% of all intervals made like this contain the true value.
Z = 1.96
# A real difference of the planned size is noticed in 80% of all tests.
Z_POWER = 0.84
# The error rate to plan with, when the route has hardly been used.
USUAL_ERROR_RATE = 0.05
ENOUGH_TO_MEASURE = 100
BASELINE_DAYS = 7

SHADOW_DAYS = 30
# From here on two answers count as nearly the same. Measured with 16 pairs on 23 Dec 2026: the same
# in other words is 0.92 to 0.99, something else 0.47 to 0.86, and one wrong detail 0.86 to 0.95.
NEARLY_SAME = 0.9

api = APIRouter(dependencies=[Depends(admin_only)])

Pair = tuple[int, int]  # how many of how many

# --- Arithmetic -------------------------------------------------------------------------------


def wilson(part: int, whole: int) -> tuple[float, float]:
    """The 95% interval of a share. Unlike the simple formula it also works close to 0% and 100%."""
    if not whole:
        return 0.0, 1.0
    p, z2 = part / whole, Z * Z
    middle = p + z2 / (2 * whole)
    half = Z * math.sqrt(p * (1 - p) / whole + z2 / (4 * whole**2))
    return (middle - half) / (1 + z2 / whole), (middle + half) / (1 + z2 / whole)


def difference(a: Pair, b: Pair) -> dict[str, float] | None:
    """Share of B minus share of A, with Newcombe's 95% interval. None while one side is empty.

    It takes every request as independent. The requests of one person are not quite, so with a few
    very busy people the true interval is wider.
    """
    if not a[1] or not b[1]:
        return None
    share_a, share_b = a[0] / a[1], b[0] / b[1]
    (low_a, high_a), (low_b, high_b) = wilson(*a), wilson(*b)
    found = share_b - share_a
    return {
        "found": found,
        "low": found - math.hypot(share_b - low_b, high_a - share_a),
        "high": found + math.hypot(high_b - share_b, share_a - low_a),
    }


def requests_needed(error_rate: float, change_by: float, share_b: float) -> int:
    """How many requests both arms need together, to notice that the error rate of B is this much
    higher. The smaller the change or the share of B, the more."""
    other = error_rate + change_by if error_rate < 0.5 else error_rate - change_by
    spread = error_rate * (1 - error_rate) / (1 - share_b) + other * (1 - other) / share_b
    return math.ceil((Z + Z_POWER) ** 2 * spread / change_by**2)


def requests_missing(test: dict[str, Any], a: int, b: int) -> int:
    """What is left of the plan. Each arm must get its own part, so the slower one decides."""
    parts = (1 - test["share"], a), (test["share"], b)
    return max(0, *(math.ceil(test["needed"] - count / part) for part, count in parts))


def verdict(
    missing: int, errors: dict[str, float] | None, thumbs: dict[str, float] | None
) -> tuple[str, str]:
    """The colour and the sentence. A difference is clear when 0 is outside of its interval."""
    if missing:
        return "wait", f"Too early: about {missing:,} more requests are needed."
    # One clear drawback is enough to say no, so these come first.
    if errors and errors["low"] > 0:
        return "bad", "B is worse: it fails more often."
    if thumbs and thumbs["high"] < 0:
        return "bad", "B is worse: it gets fewer thumbs up."
    if errors and errors["high"] < 0:
        return "good", "B is better: it fails less often."
    if thumbs and thumbs["low"] > 0:
        return "good", "B is better: it gets more thumbs up."
    return "idle", "No clear difference."


# --- Reading ----------------------------------------------------------------------------------

ROUTES = """
SELECT r.id, r.xmin::text AS version, r.name, r.candidate_models AS models, r.ab_split AS test,
       r.shadow_model, round(r.shadow_rate::numeric, 4)::float8 AS shadow_rate,
       t.id AS team_id, t.name AS team
FROM routes r JOIN teams t ON t.id = r.team_id
"""
LIST = f"{ROUTES} ORDER BY r.ab_split IS NULL AND r.shadow_model IS NULL, t.name, r.name LIMIT 500"

# The requests that say something about a model: it was really asked, and the caller stayed.
COUNTS = """
team_id = $1 AND route = $2 AND started_at >= $3 AND NOT cache_hit AND attempts <> '[]'
AND error_code IS DISTINCT FROM 'client_disconnected'
"""
# Also when another model then saved the answer. Otherwise a bad B would hide behind the others.
FAILED = "(fallback OR status <> 'ok')"

BASELINE = f"""
SELECT count(*) AS requests, count(*) FILTER (WHERE {FAILED}) AS failed
FROM traces WHERE {COUNTS}
"""  # noqa: S608 - only our own constants are put in

# `skipped`: B was the arm, but its model was paused or out of free requests, so it was not asked
# first. Such a request says nothing about it.
ARMS = f"""
SELECT ab_arm AS arm, ab_arm = 'b' AND attempts -> 0 ->> 'model' <> $5 AS skipped,
       count(*) AS requests, count(*) FILTER (WHERE {FAILED}) AS failed,
       percentile_cont(ARRAY[0.5, 0.95]) WITHIN GROUP (ORDER BY latency_ms)
           FILTER (WHERE status = 'ok') AS latency,
       avg(cost_inr) * 1000 AS cost_1000,
       count(score) AS votes, count(*) FILTER (WHERE score = 1) AS thumbs_up
FROM traces LEFT JOIN feedback USING (team_id, trace_id)
WHERE {COUNTS} AND ab_arm IS NOT NULL AND started_at < $4
GROUP BY 1, 2
"""  # noqa: S608

NO_REQUESTS = {"requests": 0, "failed": 0, "latency": None, "cost_1000": None}
NO_REQUESTS |= {"votes": 0, "thumbs_up": 0}

# Both sides from the same requests: those that the candidate answered.
CANDIDATES = """
SELECT candidate_model AS model, count(*) AS requests, count(error_code) AS failed,
       count(similarity) AS compared, count(*) FILTER (WHERE similarity >= $4::real) AS same,
       percentile_cont(ARRAY[0.5, 0.95]) WITHIN GROUP (ORDER BY latency_ms)
           FILTER (WHERE error_code IS NULL) AS latency,
       percentile_cont(ARRAY[0.5, 0.95]) WITHIN GROUP (ORDER BY live_latency_ms)
           FILTER (WHERE error_code IS NULL) AS live_latency,
       avg(cost_inr) FILTER (WHERE error_code IS NULL) * 1000 AS cost_1000,
       avg(live_cost_inr) FILTER (WHERE error_code IS NULL) * 1000 AS live_cost_1000,
       array_agg(DISTINCT live_model) AS live_models
FROM shadow_results WHERE team_id = $1 AND route = $2 AND created_at >= $3
GROUP BY candidate_model ORDER BY max(created_at) DESC
"""


async def route_of(request: Request, route_id: int) -> dict[str, Any]:
    if rows := await rows_of(request, f"{ROUTES} WHERE r.id = $1", route_id):
        return rows[0]
    raise GatewayError("not_found", "There is no such route.")


async def read(request: Request, sql: str, *values: Any) -> list[dict[str, Any]]:
    return [dict(row) for row in await request.app.state.readonly.fetch(sql, *values)]


@api.get("/api/experiments/{route_id}")
async def results_of(request: Request, route_id: Id) -> dict[str, Any]:
    """The route with its test, if there is or was one, and with all shadow candidates."""
    route = await route_of(request, route_id)
    who, since = (route["team_id"], route["name"]), datetime.now(IST) - timedelta(days=SHADOW_DAYS)
    route["candidates"] = await read(request, CANDIDATES, *who, since, NEARLY_SAME)
    test = route["test"]
    if not test:
        return route | {"test": None}
    started = datetime.fromisoformat(test["started_at"])
    ended = datetime.fromisoformat(test["ended_at"]) if "ended_at" in test else None
    until = ended or datetime.now(IST)
    rows = await read(request, ARMS, *who, started, until, test["model"])
    found = {(row.pop("arm"), row.pop("skipped")): row for row in rows}
    a, b = (found.get((arm, False), NO_REQUESTS) for arm in "ab")
    errors = difference((a["failed"], a["requests"]), (b["failed"], b["requests"]))
    thumbs = difference((a["thumbs_up"], a["votes"]), (b["thumbs_up"], b["votes"]))
    look, sentence = verdict(requests_missing(test, a["requests"], b["requests"]), errors, thumbs)
    route["test"] = test | {
        "started_at": started,
        "ended_at": ended,
        "a": a | {"error_rate": share(a["failed"], a["requests"])},
        "b": b | {"error_rate": share(b["failed"], b["requests"])},
        "skipped": found.get(("b", True), NO_REQUESTS)["requests"],
        "errors": errors,
        "thumbs": thumbs,
        "look": look,
        "verdict": sentence,
    }
    return route


# --- Writing ----------------------------------------------------------------------------------


Percent = Annotated[Decimal, Field(ge=1, le=100)]
UpToHalf = Annotated[Decimal, Field(ge=1, le=50)]


class NewTest(Body):
    model: str
    share_percent: UpToHalf = Decimal(10)
    # The smallest change of the error rate that matters, in percentage points.
    points: UpToHalf = Decimal(5)
    version: str


class StopTest(Body):
    version: str


class Shadow(Body):
    candidate: str | None = None  # None switches it off
    rate_percent: Percent = Decimal(10)
    version: str


async def check_model(request: Request, field: str, model: str) -> None:
    if model not in await load_catalog(request.app.state.db):
        raise Refused(field, "Choose a model of our catalog.", 400)


@api.post("/api/experiments/{route_id}/test", **CHANGE)
async def start_test(request: Request, route_id: Id, new: NewTest) -> dict[str, Any]:
    route = await route_of(request, route_id)
    if is_running(route["test"]):
        raise Refused("", "A test runs on this route already. Stop it first.")
    await check_model(request, "model", new.model)
    if route["models"] == [new.model]:
        raise Refused("model", "The route has only this model, so both arms would be equal.", 400)
    now = datetime.now(IST)
    week = now - timedelta(days=BASELINE_DAYS)
    [seen] = await read(request, BASELINE, route["team_id"], route["name"], week)
    known = seen["requests"] >= ENOUGH_TO_MEASURE
    error_rate = seen["failed"] / seen["requests"] if known else USUAL_ERROR_RATE
    share_b, change_by = float(new.share_percent / 100), float(new.points / 100)
    test = {
        "model": new.model,
        "share": share_b,
        "started_at": now.isoformat(),
        # Fixed now. A number that is chosen while looking at the results could be chosen to fit.
        "needed": requests_needed(error_rate, change_by, share_b),
        "error_rate": error_rate,
        "change_by": change_by,
    }
    return await change(
        request,
        f"route {route['name']} of team {route['team_id']}: A/B test with {new.model},"
        f" {new.share_percent:g}% of the requests",
        "UPDATE routes SET ab_split = $3 WHERE id = $1 AND xmin::text = $2 RETURNING id",
        route_id,
        new.version,
        test,
    )


@api.post("/api/experiments/{route_id}/stop", **CHANGE)
async def stop_test(request: Request, route_id: Id, seen: StopTest) -> dict[str, Any]:
    """The results stay until the next test of this route starts."""
    route = await route_of(request, route_id)
    if not is_running(route["test"]):
        raise Refused("", "No test runs on this route.")
    return await change(
        request,
        f"route {route['name']} of team {route['team_id']}: A/B test stopped",
        "UPDATE routes SET ab_split = $3 WHERE id = $1 AND xmin::text = $2 RETURNING id",
        route_id,
        seen.version,
        route["test"] | {"ended_at": datetime.now(IST).isoformat()},
    )


@api.post("/api/experiments/{route_id}/shadow", **CHANGE)
async def set_shadow(request: Request, route_id: Id, new: Shadow) -> dict[str, Any]:
    route = await route_of(request, route_id)
    if new.candidate:
        await check_model(request, "candidate", new.candidate)
    rate = float(new.rate_percent / 100) if new.candidate else 0
    return await change(
        request,
        f"route {route['name']} of team {route['team_id']}: shadow traffic"
        f" {route['shadow_model']} {route['shadow_rate']:g} -> {new.candidate} {rate:g}",
        "UPDATE routes SET shadow_model = $3, shadow_rate = $4"
        " WHERE id = $1 AND xmin::text = $2 RETURNING id",
        route_id,
        new.version,
        new.candidate or None,
        rate,
    )


def is_running(test: dict[str, Any] | None) -> bool:
    return bool(test) and not test.get("ended_at")


# --- Pages ------------------------------------------------------------------------------------


@api.get("/experiments")
async def list_experiments(request: Request) -> HTMLResponse:
    routes = await rows_of(request, LIST)
    return page(request, "experiments.html", routes=routes, is_running=is_running)


@api.get("/experiments/{route_id}")
async def show_experiment(request: Request, route_id: Id, saved: int | None = None) -> HTMLResponse:
    return await experiment_page(request, route_id, saved=saved)


@api.post("/experiments/{route_id}/test", **CHANGE)
async def start_test_by_form(request: Request, route_id: Id) -> Response:
    return await save(request, route_id, start_test, NewTest)


@api.post("/experiments/{route_id}/stop", **CHANGE)
async def stop_test_by_form(request: Request, route_id: Id) -> Response:
    return await save(request, route_id, stop_test, StopTest)


@api.post("/experiments/{route_id}/shadow", **CHANGE)
async def set_shadow_by_form(request: Request, route_id: Id) -> Response:
    return await save(request, route_id, set_shadow, Shadow)


async def save(request: Request, route_id: int, action: Any, body: type[Body]) -> Response:
    """What the three forms share: the same functions as the JSON API, and mistakes on the page."""
    typed = first(await read_form(request), *body.model_fields)
    try:
        done = await action(request, route_id, body.model_validate(typed))
    except (ValidationError, Refused) as exc:
        problems = problems_of(exc)
        if "version" in problems:
            del typed["version"]  # the page shows what is saved now, so it gets the new version
        return refused(await experiment_page(request, route_id, typed, problems), exc)
    return RedirectResponse(f"/experiments/{route_id}?saved={done['live_within_s']}", 303)


async def experiment_page(
    request: Request,
    route_id: int,
    typed: dict[str, str] | None = None,
    problems: dict[str, str] | None = None,
    saved: int | None = None,
) -> HTMLResponse:
    route = await results_of(request, route_id)
    usual = {
        "model": "",
        "share_percent": "10",
        "points": "5",
        "candidate": route["shadow_model"] or "",
        "rate_percent": f"{route['shadow_rate'] * 100 or 10:g}",
        "version": route["version"],
    }
    return page(
        request,
        "experiment.html",
        r=route,
        running=is_running(route["test"]),
        typed=usual | (typed or {}),
        problems=problems or {},
        saved=saved,
        catalog=await load_catalog(request.app.state.db),
        days=SHADOW_DAYS,
    )
