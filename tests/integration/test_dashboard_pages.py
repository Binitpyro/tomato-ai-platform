"""The pages of the control plane against real stores, compared with figures added up by hand."""

import json
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import asyncpg
import httpx
import pytest
from pydantic import SecretStr
from redis.asyncio import Redis

from common.config import IST, Settings
from common.trace import TRACE_STREAM, dropped_key
from control import dashboard
from control.dashboard import WINDOWS, Dashboard, open_readonly
from control.main import app
from tests.unit.test_gateway_fakes import redis_away

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 23, 0, 30, tzinfo=IST)  # half an hour into an Indian day
ADMIN = ("admin", "let-me-in")


async def add_team(db: asyncpg.Connection, name: str, kind: str = "normal", budget=None) -> int:
    sql = "INSERT INTO teams (name, kind, budget_inr_month) VALUES ($1, $2, $3) RETURNING id"
    return await db.fetchval(sql, name, kind, budget)


async def add_trace(db: asyncpg.Connection, trace_id: str, at: datetime, **fields: Any) -> None:
    await db.execute("SELECT create_trace_partition($1)", at.astimezone(IST).date())
    row = {"latency_ms": 100.0, "status": "ok", "http_status": 200} | fields
    row |= {"trace_id": trace_id, "started_at": at}
    row["attempts"] = json.dumps(row.get("attempts", []))
    names, places = ", ".join(row), ", ".join(f"${n}" for n in range(1, len(row) + 1))
    await db.execute(f"INSERT INTO traces ({names}) VALUES ({places})", *row.values())


def attempt(model: str, outcome: str = "ok", ms: float = 80) -> dict[str, Any]:
    provider = model.split("/")[0]
    return {"provider": provider, "model": model, "outcome": outcome, "status": 200,
            "latency_ms": ms, "tokens_in": 1, "tokens_out": 2}  # fmt: skip


@pytest.fixture
async def board(db, redis, empty_db_settings) -> AsyncIterator[Dashboard]:
    async with await open_readonly(empty_db_settings) as pool:
        yield Dashboard(pool, redis, empty_db_settings)


@asynccontextmanager
async def browser(board: Dashboard, **login: str) -> AsyncIterator[httpx.AsyncClient]:
    """The real app, without its start-up code, which would connect to the usual stores."""
    app.state.settings = board.settings.model_copy(
        update={"admin_password": SecretStr(ADMIN[1])} | login
    )
    app.state.dashboard, app.state.readonly = board, board.db
    app.state.redis = redis_away()  # the limit for guesses is in test_admin_pages.py
    transport = httpx.ASGITransport(app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


# --- Figures ----------------------------------------------------------------------------------


async def test_figures_of_the_last_hour(db, board):
    team = await add_team(db, "support")
    evals = await add_team(db, "evals", "eval")
    minute = timedelta(minutes=1)
    for number, ms in enumerate((100, 200, 300, 400, 1000)):
        await add_trace(db, f"ok{number}", NOW - number * minute, team_id=team, latency_ms=ms,
                        overhead_ms=ms / 100, ttfb_ms=50 if number < 2 else None,
                        fallback=number == 0, cache_hit=number == 1)  # fmt: skip
    # Three failures ...
    await add_trace(db, "f1", NOW, team_id=team, status="error", http_status=502,
                    error_code="provider_unavailable", latency_ms=9999)  # fmt: skip
    await add_trace(db, "f2", NOW, team_id=team, status="partial",
                    error_code="provider_unavailable")  # fmt: skip
    await add_trace(db, "f3", NOW, team_id=team, status="error", http_status=429,
                    error_code="rate_limit_exceeded",
                    attempts=[attempt("groq/a", "rate_limited")])  # fmt: skip
    # ... two refusals and two callers who left ...
    await add_trace(db, "r1", NOW, team_id=team, status="error", http_status=429,
                    error_code="rate_limit_exceeded", latency_ms=1)  # fmt: skip
    await add_trace(db, "r2", NOW, status="error", http_status=401, error_code="invalid_api_key")
    for name, state, code in (("l1", "partial", 200), ("l2", "error", 499)):
        await add_trace(db, name, NOW, team_id=team, status=state, http_status=code,
                        error_code="client_disconnected")  # fmt: skip
    # ... and what must not count: evals, and what is older than an hour.
    await add_trace(db, "e1", NOW, team_id=evals, latency_ms=5000)
    await add_trace(db, "old", NOW - timedelta(minutes=61), team_id=team, latency_ms=5000)

    figures = await board.collect(WINDOWS["1h"], NOW)

    assert figures.totals == {
        "requests": 12, "per_minute": 0.2, "answered": 5, "failed": 3, "refused": 2, "left": 2,
        "error_rate": 3 / 8, "fallbacks": 1, "cache_hits": 1, "cache_rate": 1 / 5,
    }  # fmt: skip
    # Between 400 and 1000 at rank 0.95 * 4 = 3.8: 400 + 0.8 * 600.
    assert figures.times["latency"] == pytest.approx([300, 880])
    assert figures.times["overhead"] == pytest.approx([3, 8.8])
    assert figures.times["first_byte"] == pytest.approx([50, 50])
    assert sum(sum(bar["parts"].values()) for bar in figures.chart["bars"]) == 12

    day = await board.collect(WINDOWS["24h"], NOW)
    assert day.totals["requests"] == 13


async def test_spend_follows_the_indian_day_and_month(db, board):
    support = await add_team(db, "support", budget=Decimal(10))
    evals = await add_team(db, "evals", "eval")
    midnight = NOW.replace(minute=0)
    second = timedelta(seconds=1)
    await add_trace(db, "a", midnight - second, team_id=support, cost_inr=Decimal("1"))  # 23:59:59
    await add_trace(db, "b", midnight + second, team_id=support, cost_inr=Decimal("2"))  # 00:00:01
    month = NOW.replace(day=1, minute=0)
    await add_trace(db, "c", month - second, team_id=support, cost_inr=Decimal("100"))
    await add_trace(db, "d", month, team_id=support, cost_inr=Decimal("4"))
    await add_trace(db, "e", NOW, team_id=evals, cost_inr=Decimal("50"))
    await add_trace(db, "f", NOW, team_id=999, cost_inr=Decimal("0.5"))

    spend = (await board.collect(WINDOWS["1h"], NOW)).spend

    rows = [(row["team"], row["today"], row["month"], row["used"]) for row in spend["top"]]
    assert rows == [("support", 2, 7, 0.7), ("deleted team", Decimal("0.5"), Decimal("0.5"), None)]
    assert spend["all"] == {"teams": 2, "today": Decimal("2.5"), "month": Decimal("7.5")}
    assert spend["evals"] == {"teams": 1, "today": 50, "month": 50}


async def test_models_breakers_and_quota(db, redis, board):
    first, second = await db.fetch(
        "SELECT id, provider, rpd_limit FROM models WHERE provider IN ('groq', 'gemini')"
        " AND listed ORDER BY provider DESC, id LIMIT 2"
    )
    down, up = f"cb:{first['provider']}", first["id"]
    answered, broken = attempt(up), attempt(up, "timeout")
    await add_trace(db, "1", NOW, attempts=[answered])
    await add_trace(db, "2", NOW, attempts=[broken, attempt(second["id"])], fallback=True)
    await add_trace(db, "3", NOW, attempts=[attempt(up, "chaos"), attempt(second["id"])])
    await add_trace(db, "4", NOW, attempts=[attempt(up, "cancelled")], status="error")
    now, _ = await redis.time()
    await redis.hset(down, mapping={"state": "open", "until": now + 30})
    await redis.hset(f"cb:5:{second['provider']}", mapping={"state": "open", "until": now + 30})
    await redis.hset(f"quota:{up}:day", mapping={now // 3600: 4, now // 3600 - 40: 50})
    await redis.xadd(TRACE_STREAM, {"event": "{}"})
    await redis.set(dropped_key(), 7)

    figures = await board.collect(WINDOWS["1h"], NOW)

    rows = {f"{row['provider']}/{row['model']}": row for row in figures.models}
    assert (rows[up]["calls"], rows[up]["error_rate"]) == (2, 0.5)
    assert rows[up]["share"] == pytest.approx(1 / 3)
    assert rows[second["id"]]["calls"] == 2
    assert rows[up]["left"] == f"{first['rpd_limit'] - 4:,} of {first['rpd_limit']:,}"
    # One team's chaos test is nobody else's business.
    open_ones = [name for name, state in figures.breakers.items() if state != "closed"]
    assert open_ones == [first["provider"]]
    assert (figures.waiting, figures.dropped) == (1, 7)


async def test_many_viewers_share_one_set_of_queries(board, monkeypatch):
    asked = 0
    collect = board.collect

    async def count(*args):
        nonlocal asked
        asked += 1
        return await collect(*args)

    monkeypatch.setattr(board, "collect", count)
    async with browser(board) as client:
        for _ in range(20):
            assert (await client.get("/dashboard")).status_code == 200
        assert asked == 1
        monkeypatch.setattr(dashboard, "FRESH_S", 0)
        await client.get("/")
        assert asked == 2


# --- The public page --------------------------------------------------------------------------


async def test_the_page_shows_no_personal_things_and_escapes_names(db, board):
    now = datetime.now(IST)
    team = await add_team(db, "<script>alert(1)</script>")
    await add_trace(db, "trace-id-1", now, team_id=team, session_id="session-1", key_id=4711,
                    cost_inr=Decimal(1), redacted_preview="hello",
                    requested_model="wish-1")  # fmt: skip
    async with browser(board) as client:
        page = (await client.get("/dashboard?window=24h")).text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page and "<script>alert" not in page
    for private in ("trace-id-1", "session-1", "4711", "hello", "wish-1"):
        assert private not in page


@pytest.mark.parametrize("window", ["1h", "24h", "nonsense", ""])
async def test_an_empty_platform_has_a_dashboard_too(board, window):
    async with browser(board) as client:
        answer = await client.get("/dashboard", params={"window": window})
    assert answer.status_code == 200
    assert "Not available" not in answer.text and "No spend this month" in answer.text


async def test_without_redis_the_rest_is_there(db, board, monkeypatch):
    board.redis = Redis(host="127.0.0.1", port=1)
    async with browser(board) as client:
        page = (await client.get("/dashboard")).text
    await board.redis.aclose()
    assert page.count("Not available") == 2
    assert "No spend this month" in page and "not available" in page


async def test_without_postgres_the_rest_is_there(redis):
    settings = Settings(database_url="postgresql://nobody:x@127.0.0.1:1/nothing")
    async with await open_readonly(settings) as pool:
        async with browser(Dashboard(pool, redis, settings)) as client:
            answer = await client.get("/dashboard")
    assert answer.status_code == 200
    assert "0 events are waiting" in answer.text and "Not available: Postgres" in answer.text


async def test_a_slow_query_is_given_up(empty_db_settings, db, redis, monkeypatch):
    monkeypatch.setattr(dashboard, "QUERY_LIMIT_S", 1)
    async with await open_readonly(empty_db_settings) as pool:
        assert await Dashboard(pool, redis, empty_db_settings)._ask("SELECT pg_sleep(20)") is None


async def test_the_pages_cannot_write(board):
    with pytest.raises(asyncpg.ReadOnlySQLTransactionError):
        await board.db.execute("DELETE FROM traces")


async def test_the_read_only_role_may_read_everything_the_pages_need(db, empty_db_settings):
    """SET ROLE and no login: a password would change the role of a running stack."""
    async with await open_readonly(empty_db_settings) as pool:
        async with pool.acquire() as conn:
            await conn.execute("SET ROLE tomato_readonly")
            for sql in (dashboard.CATALOG, "SELECT 1 FROM teams, traces, models LIMIT 1"):
                await conn.fetch(sql)
            now = datetime.now(IST)
            await conn.fetch(dashboard.TIMES, now)
            await conn.fetch(dashboard.MODELS, now)
            await conn.fetch(dashboard.SPEND, now, now)
            await conn.fetch(dashboard.BARS, now, timedelta(minutes=1), now)


# --- Trace pages ------------------------------------------------------------------------------


def listed(page: str) -> list[str]:
    return re.findall(r'href="/traces/([^"]+)"', page)


@pytest.mark.parametrize("path", ["/traces", "/traces/abc", "/session?id=x"])
async def test_no_login_means_401(board, path):
    async with browser(board) as client:
        assert (await client.get(path)).status_code == 401
        assert (await client.get(path, auth=("admin", "wrong"))).status_code == 401
    async with browser(board, admin_password=SecretStr("")) as client:
        assert (await client.get(path, auth=("admin", ""))).status_code == 401


async def test_the_list_and_its_filters(db, board):
    now = datetime.now(IST)
    support, search = await add_team(db, "support"), await add_team(db, "search")
    await add_trace(db, "a", now - timedelta(seconds=3), team_id=support, provider="groq")
    await add_trace(db, "b", now - timedelta(seconds=2), team_id=search, provider="gemini",
                    status="error", http_status=502, session_id="s/1 &x")  # fmt: skip
    await add_trace(db, "c", now - timedelta(seconds=1), team_id=support, provider="gemini",
                    session_id="s/1 &x")  # fmt: skip
    wanted = {
        "": ["c", "b", "a"],
        "team=support": ["c", "a"],
        "team=nobody": [],
        "status=error": ["b"],
        "provider=gemini": ["c", "b"],
        "provider=gemini&team=support": ["c"],
        "session=s/1 %26x": ["c", "b"],
        "team=%00": ["c", "b", "a"],
        "status=%27;--": [],
    }
    async with browser(board) as client:
        client.auth = ADMIN
        for query, ids in wanted.items():
            answer = await client.get(f"/traces?{query}")
            assert (answer.status_code, listed(answer.text)) == (200, ids), query
            assert answer.headers["cache-control"] == "no-store"
        link = re.search(r'href="(/session[^"]+)"', (await client.get("/traces")).text)[1]
        steps = (await client.get(link)).text
        assert listed(steps) == ["b", "c"], "the steps of a session, the first one first"
        assert (await client.get("/session?id=other")).status_code == 404


async def test_older_traces_are_one_click_away(db, board):
    now = datetime.now(IST)
    for number in range(60):
        await add_trace(db, f"t{number:02}", now - timedelta(seconds=number), session_id="long")
    async with browser(board) as client:
        client.auth = ADMIN
        first = (await client.get("/traces?session=long")).text
        by_phone = (await client.get("/traces?session=9876543210")).text
        assert "9876543210" not in by_phone and "[PHONE_1]" in by_phone  # as it is stored
        link = re.search(r'href="(\?[^"]+before[^"]+)"', first)[1].replace("&amp;", "&")
        second = (await client.get(f"/traces{link}")).text
    assert listed(first) + listed(second) == [f"t{number:02}" for number in range(60)]
    assert "Older traces" not in second


async def test_a_trace_shows_every_attempt(db, board):
    at = datetime.now(IST)
    attempts = [attempt("groq/a", "timeout", 60), attempt("gemini/b", "ok", 30)]
    await add_trace(db, "one", at, attempts=attempts, redacted_preview="<b>[PHONE_1]</b>")
    async with browser(board) as client:
        client.auth = ADMIN
        page = (await client.get("/traces/one")).text
        assert (await client.get("/traces/other")).status_code == 404
    assert page.index("groq/a") < page.index("timeout") < page.index("gemini/b")
    assert 'x="60.0%" width="30.0%"' in page
    assert "&lt;b&gt;[PHONE_1]&lt;/b&gt;" in page


async def test_static_files_come_from_us(board):
    async with browser(board) as client:
        page = (await client.get("/dashboard")).text
        for link in re.findall(r'(?:src|href)="([^"]+\.(?:js|css|svg))"', page):
            assert link.startswith("/static/")
            assert (await client.get(link)).status_code == 200
