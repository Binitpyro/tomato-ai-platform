"""Every kind of request, sent through Caddy, ends up as one trace and on the dashboard.

Trace ids are looked up in the stack's own database: set TEST_DATABASE_URL to it.
"""

import asyncio
import os
import re
import time

import asyncpg
import httpx
import pytest

from common.config import Settings
from tests.grader.client import BASE_URL, Gateway, chaos, chat_body

pytestmark = pytest.mark.stack

DATABASE_URL = os.environ.get("TEST_DATABASE_URL") or Settings().database_url
IN_POSTGRES_S = 3
ON_DASHBOARD_S = 15


def fetch(sql: str, *values) -> list[asyncpg.Record]:
    async def ask() -> list[asyncpg.Record]:
        conn = await asyncpg.connect(DATABASE_URL, timeout=5)
        try:
            return await conn.fetch(sql, *values)
        finally:
            await conn.close()

    return asyncio.run(ask())


def requests_on_dashboard(http: httpx.Client) -> int:
    page = http.get(f"{BASE_URL}/dashboard?window=24h").raise_for_status().text
    return int(re.search(r'Requests</h3><p class="value">([\d,]+)<', page)[1].replace(",", ""))


def test_every_request_is_traced_once_and_soon(gateway: Gateway):
    team, broke = gateway.new_team(), gateway.new_team(rpm=0)
    url = f"{BASE_URL}/v1/chat/completions"
    # Requests of the tests before this one take about 5 s to show up. They must not count here.
    time.sleep(6)
    before = requests_on_dashboard(gateway.http)

    expected = {}

    def sent(response: httpx.Response, *result) -> None:
        expected[response.headers["x-request-id"]] = result

    sent(team.post(), "ok", 200, None)
    sent(team.post(stream=True), "ok", 200, None)
    everybody = chaos(*gateway.providers())
    sent(team.post(headers=everybody), "error", 502, "provider_unavailable")
    sent(broke.post(), "error", 429, "rate_limit_exceeded")
    sent(gateway.http.post(url, json=chat_body(), headers={"Authorization": "Bearer nobody"}),
         "error", 401, "invalid_api_key")  # fmt: skip
    for provider in gateway.providers():
        gateway.mock.set(provider, tokens=100, seconds=5)
    headers = {"Authorization": f"Bearer {team.api_key}"}
    body = chat_body(stream=True)
    with gateway.http.stream("POST", url, json=body, headers=headers) as response:
        next(response.iter_lines())
        sent(response, "partial", 200, "client_disconnected")
    started = time.monotonic()

    sql = "SELECT trace_id, status, http_status, error_code FROM traces WHERE trace_id = ANY($1)"
    rows = []
    while len(rows) < len(expected) and time.monotonic() - started < IN_POSTGRES_S:
        rows = fetch(sql, list(expected))
    assert {row[0]: tuple(row)[1:] for row in rows} == expected
    while requests_on_dashboard(gateway.http) < before + len(expected):
        assert time.monotonic() - started < ON_DASHBOARD_S
        time.sleep(0.5)

    time.sleep(2)  # long enough for a second copy to arrive
    assert len(fetch(sql, list(expected))) == len(expected)
    assert requests_on_dashboard(gateway.http) == before + len(expected)
