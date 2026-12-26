"""What the dashboard makes of the numbers, and the admin login. No stores are needed."""

from datetime import datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from fastapi import APIRouter, Depends, FastAPI
from pydantic import SecretStr
from test_gateway_fakes import redis_away

from common.config import IST, Settings
from control.dashboard import (
    TOP_TEAMS,
    WINDOWS,
    breaker_state,
    chart,
    duration,
    model_rows,
    percent,
    requests_today,
    round_up,
    rupees,
    top_teams,
)
from control.login import admin_only
from control.traces import timeline


def spender(name: str, month: str, kind: str = "normal", budget: str | None = "100") -> dict:
    limit = Decimal(budget) if budget is not None else None
    return {
        "team": name,
        "kind": kind,
        "budget": limit,
        "today": Decimal(1),
        "month": Decimal(month),
    }


def test_many_teams_become_the_top_ones_and_a_sum():
    rows = [spender(f"t{n}", "10") for n in range(TOP_TEAMS + 5)] + [spender("e", "7", "eval")]
    spend = top_teams(rows)
    assert len(spend["top"]) == TOP_TEAMS
    assert spend["others"] == {"teams": 5, "today": 5, "month": 50}
    assert spend["all"] == {"teams": TOP_TEAMS + 5, "today": TOP_TEAMS + 5, "month": 150}
    assert spend["evals"] == {"teams": 1, "today": 1, "month": 7}


@pytest.mark.parametrize(
    ("budget", "used"), [("100", 0.25), ("20", 1.25), ("0", None), (None, None)]
)
def test_used_budget(budget, used):
    assert top_teams([spender("a", "25", budget=budget)])["top"][0]["used"] == used


@pytest.mark.parametrize(
    ("state", "until", "expected"),
    [
        (None, None, "closed"),
        ("open", "101", "open"),
        ("open", "100", "due"),
        ("half_open", "101", "half_open"),
        ("half_open", "99.5", "due"),
    ],
)
def test_breaker_state(state, until, expected):
    assert breaker_state(state, until, now=100) == expected


def test_quota_forgets_what_is_older_than_a_day():
    now = 1000 * 3600 + 10
    assert requests_today({"1000": "3", "976": "5", "975": "7", "900": "11"}, now) == 8


CATALOG = [
    {"id": "groq/a", "provider": "groq", "rpd_limit": 100},
    {"id": "local/b", "provider": "local", "rpd_limit": None},
]
CALLS = [
    {"provider": "groq", "model": "groq/a", "calls": 8, "answers": 6},
    {"provider": "old", "model": "old/c", "calls": 2, "answers": 2},
]


def test_models_with_and_without_calls_and_those_that_left():
    rows = model_rows(CALLS, CATALOG, {"groq/a": 130, "local/b": 0})
    assert [(r["model"], r["share"], r["error_rate"], r["left"]) for r in rows] == [
        ("a", 0.75, 0.25, "0 of 100"),
        ("c", 0.25, 0.0, "no limit"),
        ("b", None, None, "no limit"),
    ]


@pytest.mark.parametrize(("used", "left"), [({}, None), (None, "no limit")])
def test_quota_without_redis_and_without_limits(used, left):
    assert model_rows(CALLS, CATALOG, used)[0]["left"] == left


def test_the_chart_has_every_bar_and_loses_no_request():
    now = datetime(2026, 12, 23, 0, 10, 30, tzinfo=IST)
    since, today = now - timedelta(hours=1), now.replace(hour=0, minute=0, second=0)
    rows = [
        {"starts": today - timedelta(minutes=1), "result": "answered", "requests": 5},
        {"starts": today, "result": "refused", "requests": 2},
        {"starts": today, "result": "left", "requests": 1},
        {"starts": now.replace(second=0), "result": "failed", "requests": 4},
        {"starts": since.replace(second=0), "result": "answered", "requests": 3},
    ]
    bars = chart(rows, WINDOWS["1h"], since, now, today)["bars"]
    assert len(bars) == 61
    assert (bars[0]["starts"], bars[-1]["starts"]) == (
        since.replace(second=0),
        now.replace(second=0),
    )
    assert sum(sum(bar["parts"].values()) for bar in bars) == 15
    assert bars[50]["starts"] == today and bars[50]["parts"]["refused"] == 3


@pytest.mark.parametrize(
    ("number", "top"), [(0, 2), (2, 2), (3, 10), (11, 20), (21, 50), (51, 100), (6500, 10_000)]
)
def test_the_scale_ends_at_a_round_number(number, top):
    assert round_up(number) == top


def test_numbers_for_people():
    assert [percent(x) for x in (None, 0, 0.004, 0.25, 1)] == ["–", "0%", "0.4%", "25%", "100%"]  # noqa: RUF001
    assert [duration(x) for x in (1.234, 840.4, 1234)] == ["1.2 ms", "840 ms", "1.2 s"]
    assert [rupees(Decimal(x)) for x in ("0", "0.0123", "1234.5")] == [
        "₹0.00",
        "₹0.0123",
        "₹1,234.50",
    ]


def test_attempts_are_drawn_one_after_the_other():
    lanes = timeline([{"latency_ms": 25}, {"latency_ms": 50}], 100)
    assert [(lane["left"], lane["width"]) for lane in lanes] == [(0, 25), (25, 50)]
    assert timeline([], 0) == []


# --- Login ------------------------------------------------------------------------------------


async def status(
    password: str,
    auth: tuple[str, str] | None,
    header: str | None = None,
    method: str = "GET",
    viewer: str = "",
) -> int:
    api = APIRouter(dependencies=[Depends(admin_only)])
    api.api_route("/", methods=["GET", "POST", "PATCH", "DELETE"])(lambda: "secret")
    app = FastAPI()
    app.state.settings = Settings(
        admin_user="boss", admin_password=SecretStr(password), viewer_password=SecretStr(viewer)
    )
    app.state.redis = redis_away()  # the limit for guesses is in test_admin_pages.py
    app.include_router(api)
    transport = httpx.ASGITransport(app)
    headers = {"authorization": header} if header else None
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        answer = await client.request(method, "/", auth=auth, headers=headers)
    if answer.status_code == 401:
        assert answer.headers["www-authenticate"].startswith("Basic")
    return answer.status_code


@pytest.mark.parametrize(
    ("password", "auth", "expected"),
    [
        ("right", ("boss", "right"), 200),
        ("right", None, 401),
        ("right", ("boss", "wrong"), 401),
        ("right", ("other", "right"), 401),
        ("right", ("boss", ""), 401),
        ("", ("boss", ""), 401),  # no password in the settings closes the pages
        ("", None, 401),
    ],
)
async def test_login(password, auth, expected):
    assert await status(password, auth) == expected


@pytest.mark.parametrize("method", ["GET", "POST", "PATCH", "DELETE"])
async def test_the_viewer_may_only_look(method):
    expected = 200 if method == "GET" else 403
    assert await status("right", ("viewer", "look"), None, method, viewer="look") == expected
    assert await status("right", ("viewer", "right"), None, method, viewer="look") == 401
    assert await status("right", ("boss", "look"), None, method, viewer="look") == 401
    assert await status("right", ("viewer", ""), None, method) == 401  # nobody set a password
    assert await status("right", ("boss", "right"), None, method, viewer="look") == 200


@pytest.mark.parametrize("header", ["Basic", "Basic %%%", "Bearer right", "Basic /////w=="])
async def test_a_broken_login_header_is_refused(header):
    assert await status("right", None, header) == 401
