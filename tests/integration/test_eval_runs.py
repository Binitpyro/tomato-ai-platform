"""Whole eval runs against real stores and a small gateway that gives prepared answers."""

import asyncio
import json
import re
from collections import Counter
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import datetime
from decimal import Decimal

import asyncpg
import httpx
import pytest
from pydantic import SecretStr
from redis.asyncio import Redis

import eval_runner.runner
from common.config import IST, Settings
from common.db import create_pool
from control.dashboard import open_readonly
from control.main import app
from eval_runner.refunds import CASES, store_once
from eval_runner.runner import EVAL_STREAM, Runner
from gateway.auth import hash_key

pytestmark = pytest.mark.integration

ADMIN = ("admin", "let-me-in")
A, B = "groq/gpt-oss-20b", "gemini/gemini-3.5-flash-lite"
RUN = {"dataset": "refunds", "prompt": "refund-agent", "versions": [1, 2], "models": [A, B]}

# The cases that get a wrong answer, counted from 0.
WRONG = {(A, 1): {0, 1, 2, 3, 4, 5}, (A, 2): {4, 5, 6}, (B, 1): set(range(10)), (B, 2): {19}}
# Milliseconds: the first cases are the slowest. Millionths of a rupee: the same for all cases.
COST = {(A, 1): 100, (A, 2): 200, (B, 1): 1000, (B, 2): 3000}


class FakeGateway:
    """Answers like the real one, and writes the traces that the trace worker would write."""

    def __init__(self, pool: asyncpg.Pool) -> None:
        self.pool = pool
        self.asked: list[tuple[str, int, int]] = []  # (model, version, case)
        self.headers: list[httpx.Headers] = []
        self.models = [A, B]
        # Called with (model, version, case, number of the request). Its answer comes first.
        self.trouble: Callable[..., httpx.Response | str | None] = lambda *_: None

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        key = request.headers["authorization"].removeprefix("Bearer ")
        good = await self.pool.fetchval(
            "SELECT kind = 'eval' FROM api_keys k JOIN teams t ON t.id = team_id"
            " WHERE key_hash = $1 AND revoked_at IS NULL",
            hash_key(key),
        )
        if not good:
            return problem(401, "This API key is unknown or was revoked.")
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": name} for name in self.models]})
        body = json.loads(request.content)
        assert body["prompt"]["id"] == "refund-agent/refund-agent"
        assert body["response_format"]["json_schema"]["schema"]["required"]
        model, version = body["model"], body["prompt"]["version"]
        case = int(body["prompt"]["variables"]["order"]["order_id"].removeprefix("TMT-")) - 104_233
        self.asked.append((model, version, case))
        self.headers.append(request.headers)
        expected = CASES[case][1]
        if case in WRONG[model, version]:
            expected = {"decision": "deny", "amount_inr": 1}
        answer = expected | {"reason": "<b>why</b>", "customer_message": "Hi"}
        trouble = self.trouble(model, version, case, len(self.asked))
        answered_by = trouble if isinstance(trouble, str) else model
        if isinstance(trouble, httpx.Response) and trouble.status_code != 422:
            return trouble
        trace_id = f"t{len(self.asked)}"
        await self.pool.execute(
            "INSERT INTO traces (trace_id, started_at, model, latency_ms, cost_inr, status)"
            " VALUES ($1, $2, $3, $4, $5, 'ok')",
            trace_id,
            datetime.now(IST),
            answered_by,
            1000.0 - 10 * case,
            Decimal(COST[model, version]) / 1_000_000,
        )
        if isinstance(trouble, httpx.Response):
            trouble.headers["x-request-id"] = trace_id
            return trouble
        choice = {"message": {"role": "assistant", "content": json.dumps(answer)}}
        content = {"model": answered_by, "choices": [choice]}
        return httpx.Response(200, headers={"x-request-id": trace_id}, json=content)


def problem(status: int, message: str, **headers: str) -> httpx.Response:
    return httpx.Response(status, json={"error": {"message": message}}, headers=headers)


@pytest.fixture
async def pool(db, empty_db_settings) -> AsyncIterator[asyncpg.Pool]:
    pool = await create_pool(empty_db_settings.database_url)
    await store_once(pool)
    yield pool
    await pool.close()


@pytest.fixture
async def fake(pool) -> FakeGateway:
    return FakeGateway(pool)


@pytest.fixture
async def admin(pool, redis, empty_db_settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    app.state.settings = empty_db_settings.model_copy(
        update={"admin_password": SecretStr(ADMIN[1])}
    )
    app.state.db, app.state.redis = pool, redis
    async with await open_readonly(empty_db_settings) as app.state.readonly:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://test", auth=ADMIN
        ) as client:
            yield client


@pytest.fixture(autouse=True)
def short_waits(monkeypatch) -> None:
    monkeypatch.setattr(eval_runner.runner, "FIRST_WAIT_S", 0.01)
    monkeypatch.setattr(eval_runner.runner, "LONGEST_WAIT_S", 0.05)
    monkeypatch.setattr(eval_runner.runner, "LOOK_EVERY_S", 1)


@asynccontextmanager
async def runner(pool, redis, fake: FakeGateway, limits: bool = False) -> AsyncIterator[Runner]:
    """A runner of its own process, and at the end it is killed in the middle of whatever it does.
    Without the pauses for the free limits, unless a test wants them."""
    transport = httpx.MockTransport(fake)
    async with httpx.AsyncClient(transport=transport, base_url="http://gateway") as http:
        runner = Runner(pool, redis, http, limits)
        task = asyncio.create_task(runner.work())
        try:
            yield runner
        finally:
            task.cancel()
            await asyncio.wait([task])


async def start(admin: httpx.AsyncClient, **changes) -> int:
    answer = await admin.post("/api/evals", json=RUN | changes)
    assert answer.status_code == 201, answer.text
    return answer.json()["id"]


async def ended(db, run_id: int, seconds: float = 30) -> asyncpg.Record:
    async with asyncio.timeout(seconds):
        while True:
            run = await db.fetchrow("SELECT * FROM eval_runs WHERE id = $1", run_id)
            if run["status"] in ("done", "failed"):
                return run
            await asyncio.sleep(0.02)


async def count(db, run_id: int) -> int:
    return await db.fetchval("SELECT count(*) FROM eval_results WHERE run_id = $1", run_id)


async def some_answers(db, run_id: int, at_least: int) -> None:
    async with asyncio.timeout(10):
        while await count(db, run_id) < at_least:  # noqa: ASYNC110 - it asks Postgres
            await asyncio.sleep(0.01)


def cells_of(page: str) -> list[list[str]]:
    """The rows of the first table of a page, as plain text."""
    table = page.split("<tbody>")[1].split("</tbody>")[0]
    rows = [re.findall(r"<td.*?>(.*?)</td>", row, re.S) for row in table.split("</tr>")]
    clean = [[" ".join(re.sub(r"<.*?>", " ", cell).split()) for cell in row] for row in rows]
    return [row for row in clean if row]


async def test_the_data_is_stored_once_and_never_overwritten(db, pool):
    await db.execute("UPDATE prompt_labels SET version_id = (SELECT max(id) FROM prompt_versions)")
    await db.execute("DELETE FROM dataset_items WHERE id = (SELECT min(id) FROM dataset_items)")
    await store_once(pool)
    assert await db.fetchval("SELECT count(*) FROM dataset_items") == 19
    assert await db.fetchval("SELECT count(*) FROM prompt_versions") == 2
    live = "SELECT version FROM prompt_labels l JOIN prompt_versions v ON v.id = version_id"
    assert await db.fetchval(live) == 2


async def test_a_whole_run_and_its_report(admin, db, pool, redis, fake):
    """20 cases x 2 versions x 2 models, and every figure is worked out by hand."""
    run_id = await start(admin)
    page = (await admin.get(f"/evals/{run_id}")).text
    assert "queued, 0 of 80" in " ".join(page.split())
    assert 'id="renew"' in page  # refresh.js goes on for as long as the page has this box
    async with runner(pool, redis, fake):
        run = await ended(db, run_id)
    assert (run["status"], run["error"]) == ("done", None)
    assert await count(db, run_id) == 80
    assert Counter(Counter(fake.asked).values()) == {1: 80}  # each question once
    assert {headers["cache-control"] for headers in fake.headers} == {"no-cache"}
    assert {headers["x-tomato-session"] for headers in fake.headers} == {f"eval-{run_id}"}
    assert await redis.xlen(EVAL_STREAM) == 0

    # Latencies are 810, 820 ... 1000 ms. The middle is 905, and rank 0.95 * 19 = 18.05 is 990.5.
    page = (await admin.get(f"/evals/{run_id}")).text
    assert cells_of(page) == [
        [B, "1 ✓ live", "50% of 20", "905 ms", "990 ms", "₹0.1000"],
        [f"{B} ✓ Best Promote version 2", "2", "95% of 20", "905 ms", "990 ms", "₹0.3000"],
        [A, "1 ✓ live", "70% of 20", "905 ms", "990 ms", "₹0.0100"],
        [A, "2", "85% of 20", "905 ms", "990 ms", "₹0.0200"],
    ]
    # A: 0 to 3 and 6 differ. B: 0 to 9 and 19 do. All others are the same in both versions.
    assert page.count("<details") == 5 + 11
    assert "refresh.js" not in page and "renew" not in page and "<b>why</b>" not in page
    assert f"/evals/{run_id}" in (await admin.get("/evals")).text

    promoted = await admin.post(re.search(r'action="(/prompts/.*?)"', page)[1])
    assert promoted.status_code == 303
    page = (await admin.get(f"/evals/{run_id}")).text
    assert "2 ✓ live" in cells_of(page)[1] and "Promote" not in page


async def test_a_killed_runner_goes_on_and_asks_nothing_twice(admin, db, pool, redis, fake):
    run_id = await start(admin)
    keys = []
    for part in (10, 35):
        async with runner(pool, redis, fake) as killed:
            await some_answers(db, run_id, part)
            keys.append(killed._key)
        done = await count(db, run_id)
        assert part <= done < 80
    async with runner(pool, redis, fake):
        assert (await ended(db, run_id))["status"] == "done"
    assert await count(db, run_id) == 80
    # At most the one question per model that was open when the runner died is asked again.
    assert sum(times - 1 for times in Counter(fake.asked).values()) <= 4
    good = "SELECT count(*) FROM api_keys WHERE key_hash = ANY($1) AND revoked_at IS NULL"
    assert await db.fetchval(good, [hash_key(key) for key in keys]) == 0
    sql = "SELECT count(*) FROM api_keys WHERE revoked_at IS NULL"
    assert await db.fetchval(sql) == 1


async def test_an_answer_of_another_model_is_not_scored(admin, db, pool, redis, fake):
    fake.trouble = lambda model, _v, case, _n: B if (model, case) == (A, 3) and few() else None
    left = [3]

    def few() -> bool:
        left[0] -= 1
        return left[0] >= 0

    run_id = await start(admin, models=[A])
    async with runner(pool, redis, fake):
        assert (await ended(db, run_id))["status"] == "done"
    assert await count(db, run_id) == 40
    assert len(fake.asked) == 43


async def test_a_429_is_waited_for_as_long_as_it_says(admin, db, pool, redis, fake, monkeypatch):
    waits = []
    sleep = asyncio.sleep

    async def fake_sleep(seconds: float) -> None:
        waits.append(seconds)
        await sleep(min(seconds, 0.01))

    monkeypatch.setattr(eval_runner.runner.asyncio, "sleep", fake_sleep)
    answers = {1: problem(429, "busy", **{"retry-after": "37"}), 2: problem(502, "no provider")}
    fake.trouble = lambda _m, _v, _c, number: answers.get(number)
    run_id = await start(admin, models=[A], versions=[1])
    async with runner(pool, redis, fake):
        assert (await ended(db, run_id))["status"] == "done"
    assert 37 in waits
    assert 0.02 in waits  # the second wait of our own is twice the first
    assert len(fake.asked) == 22


async def test_broken_json_scores_nothing(admin, db, pool, redis, fake):
    fake.trouble = lambda _m, _v, case, _n: problem(422, "It does not fit") if case == 9 else None
    run_id = await start(admin, models=[A], versions=[1])
    async with runner(pool, redis, fake):
        assert (await ended(db, run_id))["status"] == "done"
    row = await db.fetchrow("SELECT * FROM eval_results WHERE error IS NOT NULL")
    assert (row["output"], row["score"], row["error"]) == (None, 0, "It does not fit")
    assert row["latency_ms"] == 910


async def test_a_question_that_is_always_refused_ends_the_run(admin, db, pool, redis, fake):
    message = "prompt.variables: missing: city"
    fake.trouble = lambda _m, version, _c, _n: problem(400, message) if version == 2 else None
    run_id = await start(admin)
    async with runner(pool, redis, fake):
        run = await ended(db, run_id)
        assert (run["status"], run["error"]) == ("failed", f"400: {message}")
        asked = len(fake.asked)
        await asyncio.sleep(1.5)
        assert len(fake.asked) == asked  # and it does not start again
    page = " ".join((await admin.get(f"/evals/{run_id}")).text.split())
    assert f"failed, {await count(db, run_id)} of 80 : 400: {message}" in page
    assert "Best" not in str(cells_of(page))


async def test_a_model_that_never_answers_ends_the_run(admin, db, pool, redis, fake, monkeypatch):
    monkeypatch.setattr(eval_runner.runner, "GIVE_UP_S", 0.2)
    fake.trouble = lambda *_: problem(502, "nobody is there")
    run_id = await start(admin, models=[A], versions=[1])
    async with runner(pool, redis, fake):
        run = await ended(db, run_id)
    assert run["status"] == "failed"
    assert A in run["error"] and "nobody is there" in run["error"]


async def test_a_model_without_a_provider_ends_the_run_at_once(admin, db, pool, redis, fake):
    fake.models = [A]
    run_id = await start(admin)
    async with runner(pool, redis, fake):
        run = await ended(db, run_id)
    assert (run["status"], run["error"]) == ("failed", f"The gateway cannot call {B}.")
    assert fake.asked == []


async def test_a_deleted_version_ends_the_run(admin, db, pool, redis, fake):
    run_id = await start(admin)
    await db.execute("DELETE FROM prompt_versions WHERE version = 2")
    async with runner(pool, redis, fake):
        run = await ended(db, run_id)
    assert run["status"] == "failed" and "deleted" in run["error"]
    assert (await admin.get(f"/evals/{run_id}")).status_code == 200
    await db.execute("DELETE FROM prompts")
    assert (await admin.get(f"/evals/{run_id}")).status_code == 200
    assert (await admin.get("/evals")).status_code == 200


async def test_a_run_starts_without_redis(admin, db, pool, fake):
    app.state.redis = away = Redis(port=1, socket_connect_timeout=0.1)
    run_id = await start(admin, models=[A], versions=[1])
    async with runner(pool, away, fake):
        assert (await ended(db, run_id))["status"] == "done"


async def test_a_revoked_key_is_replaced(admin, db, pool, redis, fake):
    run_id = await start(admin)
    async with runner(pool, redis, fake):
        await some_answers(db, run_id, 5)
        await db.execute("UPDATE api_keys SET revoked_at = now()")
        assert (await ended(db, run_id))["status"] == "done"
    assert await count(db, run_id) == 80


async def test_a_postgres_that_restarts_costs_no_answer(admin, db, pool, redis, fake):
    run_id = await start(admin)
    async with runner(pool, redis, fake):
        await some_answers(db, run_id, 5)
        await db.execute(  # what a restart does to every connection
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity"
            " WHERE datname = current_database() AND pid <> pg_backend_pid()"
        )
        assert (await ended(db, run_id))["status"] == "done"
    assert await count(db, run_id) == 80


async def test_two_runs_share_the_pace_of_a_model(admin, db, pool, redis, fake, monkeypatch):
    """Half of the free requests of a minute, however many runs there are."""
    sleep, pauses = asyncio.sleep, []

    async def fake_sleep(seconds: float) -> None:
        pauses.append(seconds)
        await sleep(0)

    open_now, most = [0], [0]
    ask = Runner._answer

    async def watched(self, *args) -> None:
        open_now[0] += 1
        most[0] = max(most[0], open_now[0])
        await ask(self, *args)
        open_now[0] -= 1

    monkeypatch.setattr(Runner, "_answer", watched)
    monkeypatch.setattr(eval_runner.runner.asyncio, "sleep", fake_sleep)
    runs = [await start(admin, models=[A], versions=[version]) for version in (1, 2)]
    async with runner(pool, redis, fake, limits=True):
        for run_id in runs:
            assert (await ended(db, run_id))["status"] == "done"
    assert most == [1]
    assert pauses.count(12) == 40  # 10 a minute are allowed, so it asks 5 times


@pytest.mark.parametrize(
    ("changes", "status"),
    [
        ({"dataset": "nothing"}, 404),
        ({"prompt": "nothing"}, 404),
        ({"team": "nobody"}, 404),
        ({"versions": [1, 3]}, 404),
        ({"versions": []}, 400),
        ({"models": []}, 400),
        ({"models": ["auto"]}, 400),
        ({"models": [A, B, "gemini/gemini-3.1-flash-lite"]}, 400),  # six cells
    ],
)
async def test_a_run_that_could_not_work_is_refused(admin, db, changes, status):
    answer = await admin.post("/api/evals", json=RUN | changes)
    assert answer.status_code == status, answer.text
    assert await db.fetchval("SELECT count(*) FROM eval_runs") == 0


async def test_two_teams_with_the_same_prompt_need_the_name_of_the_team(admin, db):
    await db.execute("INSERT INTO teams (name) VALUES ('shop')")
    body = {"team": "shop", "name": "refund-agent", "template": "{{complaint}} {{order}}"}
    assert (await admin.post("/api/prompts", json=body)).status_code == 201
    answer = await admin.post("/api/evals", json=RUN)
    assert answer.status_code == 400 and "team" in answer.json()["error"]["message"]
    await start(admin, team="refund-agent")
