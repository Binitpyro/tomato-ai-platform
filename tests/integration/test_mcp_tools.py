"""What the MCP tools answer, with hand-made traces in a real Postgres."""

import json
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from test_dashboard_pages import add_trace

from common.config import IST
from common.db import create_pool
from control.dashboard import open_readonly
from eval_runner.refunds import store_once
from mcp_server.main import as_day, create_server, midnight

pytestmark = pytest.mark.integration

TODAY = datetime.now(IST).date()
YESTERDAY = TODAY - timedelta(days=1)


@pytest.fixture
async def ask(db, empty_db_settings) -> AsyncIterator[Any]:
    async with await open_readonly(empty_db_settings) as pool:
        server = create_server(pool)

        async def call(tool: str, **arguments: Any) -> Any:
            return (await server.call_tool(tool, arguments)).structured_content

        yield call


async def add_team(db, name: str, kind: str = "normal") -> int:
    return await db.fetchval(
        "INSERT INTO teams (name, kind) VALUES ($1, $2) RETURNING id", name, kind
    )


async def test_which_team_spent_the_most_yesterday(ask, db):
    search, support = await add_team(db, "search"), await add_team(db, "support")
    start, end = midnight(YESTERDAY), midnight(TODAY)
    # The first and the last moment of yesterday in India, and the moments next to them.
    rows = [(start, support, 5), (end - timedelta(milliseconds=1), support, 2), (start, search, 6),
            (end, search, 50), (start - timedelta(milliseconds=1), search, 50)]  # fmt: skip
    for number, (at, team, inr) in enumerate(rows):
        fields = {"team_id": team, "cost_inr": Decimal(inr), "tokens_in": 10, "tokens_out": 1}
        await add_trace(db, f"t{number}", at, **fields)
    answer = await ask("spend_by_team", first_day="Yesterday ")
    assert answer["first_day"] == answer["last_day"] == str(YESTERDAY)
    assert answer["teams"] == [
        {"team": "support", "inr": 7.0, "requests": 2, "tokens_in": 20, "tokens_out": 2},
        {"team": "search", "inr": 6.0, "requests": 1, "tokens_in": 10, "tokens_out": 1},
    ]
    both = await ask("spend_by_team", first_day=str(YESTERDAY), last_day="today")
    assert [team["inr"] for team in both["teams"]] == [56.0, 7.0]


async def test_health_counts_like_the_dashboard(ask, db):
    team, evals = await add_team(db, "a"), await add_team(db, "evals", "eval")
    now = datetime.now(IST) - timedelta(minutes=5)
    failed = {"status": "error", "http_status": 502, "error_code": "provider_unavailable"}
    refused = {"status": "error", "http_status": 429, "error_code": "rate_limit_exceeded"}
    rows = [{"latency_ms": 100.0}, {"latency_ms": 200.0, "fallback": True}, {"cache_hit": True},
            failed, refused, {"team_id": evals}]  # fmt: skip
    for number, fields in enumerate(rows):
        await add_trace(db, f"t{number}", now, **{"team_id": team} | fields)
    answer = await ask("health", hours=1)
    assert answer == {
        "requests": 5, "answered": 3, "failed": 1, "refused": 1, "saved_by_fallback": 1,
        "cache_hits": 1, "error_rate_percent": 25.0, "cache_hit_rate_percent": 33.3,
        "latency_p50_ms": 100, "latency_p95_ms": 190,
    }  # fmt: skip
    assert await ask("health", hours=1, team="a") == answer
    await add_team(db, "quiet")
    quiet = await ask("health", team="quiet")
    assert (quiet["requests"], quiet["error_rate_percent"], quiet["latency_p50_ms"]) == (
        0,
        None,
        None,
    )


async def test_the_live_prompt_and_the_latest_eval(ask, db, empty_db_settings):
    async with await create_pool(empty_db_settings.database_url) as pool:
        await store_once(pool)
    [prompt] = (await ask("live_prompt", name="refund-agent"))["result"]
    assert prompt["version"] == 1 and "{{complaint}}" in prompt["template"]
    versions = [
        row["id"] for row in await db.fetch("SELECT id FROM prompt_versions ORDER BY version")
    ]
    items = [
        row["id"] for row in await db.fetch("SELECT id FROM dataset_items ORDER BY id LIMIT 4")
    ]
    run = await db.fetchval(
        "INSERT INTO eval_runs (dataset_id, prompt_version_ids, models, status)"
        " SELECT id, $1, '{groq/a}', 'done' FROM datasets RETURNING id",
        versions,
    )
    for version, right in zip(versions, (1, 3), strict=True):
        for number, item in enumerate(items):
            await db.execute(
                "INSERT INTO eval_results"
                " (run_id, item_id, version_id, model, score, latency_ms, cost_inr)"
                " VALUES ($1, $2, $3, 'groq/a', $4, 100, 0.01)",
                run, item, version, float(number < right),
            )  # fmt: skip
    answer = await ask("eval_summary")
    assert answer == await ask("eval_summary", run_id=run)
    assert (answer["run_id"], answer["prompt"], answer["live_version"]) == (run, "refund-agent", 1)
    assert [cell["accuracy_percent"] for cell in answer["results"]] == [25.0, 75.0]
    assert answer["results"][0]["inr_per_100"] == 1.0
    json.dumps(answer)


@pytest.mark.parametrize(
    ("tool", "arguments", "problem"),
    [
        ("spend_by_team", {"first_day": "last week"}, "A day is"),
        ("spend_by_team", {"first_day": "today", "last_day": "yesterday"}, "before"),
        ("health", {"hours": 0}, "between"),
        ("health", {"team": "nobody\0"}, "no team"),
        ("live_prompt", {"name": "nothing"}, "No prompt"),
        ("eval_summary", {"run_id": 5}, "no such eval run"),
    ],
)
async def test_a_question_that_makes_no_sense_says_why(ask, tool, arguments, problem):
    with pytest.raises(ToolError, match=problem):
        await ask(tool, **arguments)


def test_days_far_away_are_cut():
    assert as_day("0001-01-01").year == 2026 and as_day("9999-12-31") == TODAY
