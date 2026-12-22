"""Asks every model every question of a run, with every version of the prompt, and scores it.

A run is a table: items x versions x models. Postgres holds one row for every cell that is done, so
the work left is simply the cells without a row, also after a crash. The Redis Stream only wakes the
runner up. There is one runner; a second one would ask the same questions again.
"""

import asyncio
import json
import logging
import secrets
import time
from collections import defaultdict
from typing import Any

import asyncpg
import httpx
from redis.asyncio import Redis

from eval_runner.refunds import ANSWER_SCHEMA, DATASET
from gateway.auth import hash_key
from gateway.hooks import clean_text

log = logging.getLogger(__name__)

EVAL_STREAM = "evals"
EVAL_TEAM = "evals"
KEY_RPM = 600  # our own limit must not be what slows a run down

# How often we look for runs when nobody wakes us. Redis closes a wait after 5 s by itself.
LOOK_EVERY_S = 3
# Longer than the gateway may take for an answer, 60 s.
ANSWER_LIMIT_S = 90
# A trace needs a second or two to get into Postgres.
TRACE_LIMIT_S = 15
# After a failure without a Retry-After: 30 s, 60 s and so on, at most 15 minutes.
FIRST_WAIT_S, LONGEST_WAIT_S = 30, 900
# Every daily limit is over by then: of a provider, and of our own budget.
GIVE_UP_S = 25 * 3600

ANSWER_FORMATS = {
    DATASET: {
        "type": "json_schema",
        "json_schema": {"name": "refund_decision", "schema": ANSWER_SCHEMA},
    }
}


class TryAgain(Exception):
    """No fair answer yet: a busy or broken provider, or another model that stepped in."""

    def __init__(self, problem: str, wait_s: float | None = None) -> None:
        super().__init__(problem)
        self.wait_s = wait_s


class CannotFinish(Exception):
    """The run ends as failed, with this reason."""


class Runner:
    def __init__(
        self, db: asyncpg.Pool, redis: Redis, http: httpx.AsyncClient, free_tier_limits: bool
    ) -> None:
        self._db = db
        self._redis = redis
        self._http = http
        self._free_tier_limits = free_tier_limits
        self._key: str | None = None
        self._runs: dict[int, asyncio.Task] = {}
        # One question at a time for each model, also when two runs use the same one.
        self._turn: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    async def work(self) -> None:
        """Never ends and never raises. Whatever fails is tried again."""
        try:
            while True:
                try:
                    self._key = self._key or await self._new_key()
                    await self._start_runs()
                    await self._wait_for_news()
                except Exception as exc:  # a store is away, and nothing is lost
                    log.warning("Evals are waiting: %s", type(exc).__name__)
                    await asyncio.sleep(LOOK_EVERY_S)
        finally:
            for task in self._runs.values():
                task.cancel()

    async def _new_key(self) -> str:
        """A key that only this process knows. Keys of earlier processes stop working."""
        key = f"tomato-{secrets.token_hex(24)}"
        async with self._db.acquire() as db, db.transaction():
            team_id = await db.fetchval(
                """
                INSERT INTO teams (name, kind, cache_enabled) VALUES ($1, 'eval', false)
                ON CONFLICT (name) DO UPDATE SET kind = 'eval' RETURNING id
                """,
                EVAL_TEAM,
            )
            await db.execute(
                "UPDATE api_keys SET revoked_at = now() WHERE team_id = $1 AND revoked_at IS NULL",
                team_id,
            )
            await db.execute(
                "INSERT INTO api_keys (team_id, key_hash, prefix, rpm) VALUES ($1, $2, $3, $4)",
                team_id,
                hash_key(key),
                key[:12],
                KEY_RPM,
            )
        return key

    async def _start_runs(self) -> None:
        """Start what is not finished: new runs, those of a crash, and those that just failed."""
        rows = await self._db.fetch(
            "SELECT id FROM eval_runs WHERE status IN ('queued', 'running') ORDER BY id"
        )
        for (run_id,) in rows:
            if run_id not in self._runs:
                task = self._runs[run_id] = asyncio.create_task(self._run(run_id))
                task.add_done_callback(lambda task, run_id=run_id: self._ended(run_id, task))

    def _ended(self, run_id: int, task: asyncio.Task) -> None:
        del self._runs[run_id]
        if not task.cancelled() and (problem := task.exception()):
            kinds = {type(exc).__name__ for exc in getattr(problem, "exceptions", [problem])}
            log.warning("Run %d stopped and will go on: %s", run_id, ", ".join(sorted(kinds)))

    async def _wait_for_news(self) -> None:
        news = await self._redis.xread({EVAL_STREAM: "0"}, block=LOOK_EVERY_S * 1000)
        for _, entries in news or []:
            # Gone before the work is done, on purpose: the run itself is in Postgres.
            await self._redis.xdel(EVAL_STREAM, *(entry_id for entry_id, _ in entries))

    async def _run(self, run_id: int) -> None:
        status, reason = "done", None
        try:
            run = await self._db.fetchrow(
                """
                UPDATE eval_runs r SET status = 'running' FROM datasets d
                WHERE r.id = $1 AND d.id = r.dataset_id
                RETURNING d.name AS dataset, models, cardinality(prompt_version_ids) =
                    (SELECT count(*) FROM prompt_versions WHERE id = ANY(prompt_version_ids))
                    AS complete
                """,
                run_id,
            )
            if not run["complete"]:
                raise CannotFinish("One of its prompt versions was deleted.")
            answer = await self._send("GET", "/v1/models")
            able = {model["id"] for model in answer.json()["data"]}
            if missing := sorted(set(run["models"]) - able):
                raise CannotFinish(f"The gateway cannot call {', '.join(missing)}.")
            async with asyncio.TaskGroup() as group:
                for model in run["models"]:
                    group.create_task(self._ask_all(run_id, run["dataset"], model))
        except* CannotFinish as group:
            status, reason = "failed", str(group.exceptions[0])
        await self._db.execute(
            "UPDATE eval_runs SET status = $2, error = $3, finished_at = now() WHERE id = $1",
            run_id,
            status,
            reason,
        )

    async def _ask_all(self, run_id: int, dataset: str, model: str) -> None:
        cells = await self._db.fetch(
            """
            SELECT i.id AS item_id, i.variables, i.expected, v.id AS version_id, v.version,
                   t.name || '/' || p.name AS prompt
            FROM eval_runs r
            JOIN dataset_items i ON i.dataset_id = r.dataset_id
            JOIN prompt_versions v ON v.id = ANY(r.prompt_version_ids)
            JOIN prompts p ON p.id = v.prompt_id
            JOIN teams t ON t.id = p.team_id
            WHERE r.id = $1 AND NOT EXISTS (
                SELECT FROM eval_results e
                WHERE (e.run_id, e.item_id, e.version_id, e.model) = (r.id, i.id, v.id, $2))
            ORDER BY i.id, v.version  -- in turns, so a slow hour hits both versions alike
            """,
            run_id,
            model,
        )
        limit = await self._db.fetchval("SELECT rpm_limit FROM models WHERE id = $1", model)
        # Half of the free requests of a minute. The other half is for the apps.
        pause_s = 60 / (limit / 2) if limit and self._free_tier_limits else 0
        for cell in cells:
            async with self._turn[model]:
                await self._answer(run_id, dataset, model, cell)
                await asyncio.sleep(pause_s)

    async def _answer(self, run_id: int, dataset: str, model: str, cell: asyncpg.Record) -> None:
        """Fill one cell, however long it takes."""
        body = {
            "model": model,
            "prompt": {
                "id": cell["prompt"],
                "version": cell["version"],
                "variables": cell["variables"],
            },
            "response_format": ANSWER_FORMATS.get(dataset, {"type": "json_object"}),
        }
        chat = "/v1/chat/completions"
        headers = {"Cache-Control": "no-cache", "X-Tomato-Session": f"eval-{run_id}"}
        started, wait_s = time.monotonic(), FIRST_WAIT_S
        while True:
            try:
                answer = await self._send("POST", chat, json=body, headers=headers)
                trace = await self._trace(answer.headers["x-request-id"])
                if trace["model"] != model:
                    raise TryAgain(f"{trace['model']} answered instead")
                break
            except TryAgain as exc:
                log.warning("Run %d waits for %s: %s", run_id, model, exc)
                if time.monotonic() - started > GIVE_UP_S:
                    hours = GIVE_UP_S // 3600
                    raise CannotFinish(f"{model}: no answer in {hours} hours. {exc}") from None
                await asyncio.sleep(wait_s if exc.wait_s is None else exc.wait_s)
                wait_s = min(wait_s * 2, LONGEST_WAIT_S)

        if answer.is_success:
            output, error = read_output(answer.json()["choices"][0]["message"]["content"])
        else:  # no valid JSON, also after the repair. That is the model's fault and scores 0.
            output, error = None, clean_text(answer.json()["error"]["message"])
        await self._db.execute(
            """
            INSERT INTO eval_results
                (run_id, item_id, version_id, model, output, score, latency_ms, cost_inr, error)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9) ON CONFLICT DO NOTHING
            """,
            run_id,
            cell["item_id"],
            cell["version_id"],
            model,
            output,
            score(output, cell["expected"]),
            trace["latency_ms"],
            trace["cost_inr"],
            error,
        )

    async def _send(self, method: str, path: str, **request: Any) -> httpx.Response:
        """An answer that says something about the model: a good one, or a 422 for broken JSON."""
        key = self._key
        headers = request.pop("headers", {}) | {"Authorization": f"Bearer {key}"}
        try:
            answer = await self._http.request(method, path, headers=headers, **request)
        except httpx.HTTPError as exc:
            raise TryAgain(f"the gateway does not answer ({type(exc).__name__})") from None
        if answer.is_success or answer.status_code == 422:
            return answer
        try:
            problem = answer.json()["error"]["message"]
        except (ValueError, KeyError, TypeError):
            problem = "no reason given"
        problem = f"{answer.status_code}: {problem}"
        if answer.status_code == 401:  # somebody revoked our key, so work() makes a new one
            if self._key == key:
                self._key = None
            raise TryAgain(problem, LOOK_EVERY_S)
        if answer.status_code == 429 or answer.status_code >= 500:
            wait = answer.headers.get("retry-after", "")
            raise TryAgain(problem, int(wait) if wait.isdecimal() else None)
        raise CannotFinish(problem)  # it would be refused every time, such as a missing variable

    async def _trace(self, trace_id: str) -> asyncpg.Record:
        """What the gateway wrote down about a request: who answered it, how long and for how much.

        The answer itself does not say what a repair of broken JSON has cost before.
        """
        for _ in range(TRACE_LIMIT_S * 4):
            row = await self._db.fetchrow(
                "SELECT model, latency_ms, cost_inr FROM traces WHERE trace_id = $1", trace_id
            )
            if row:
                return row
            await asyncio.sleep(0.25)
        raise TryAgain("the trace of the answer is missing")


def read_output(text: str | None) -> tuple[Any, str | None]:
    """The JSON of an answer, or the problem with it.

    Without what Postgres cannot store: zero bytes, halves of an emoji, endless numbers. An error
    while storing would repeat the question again and again, and each time it costs money.
    """
    try:
        text = json.dumps(json.loads(text or ""), ensure_ascii=False, allow_nan=False)
        return json.loads(clean_text(text).replace("\\u0000", "")), None
    except (ValueError, RecursionError):
        return None, "The answer is not JSON."


def score(output: Any, expected: dict[str, Any]) -> float:
    """1 if every expected field has exactly the expected value, else 0. Other fields are free."""
    if not isinstance(output, dict):
        return 0.0
    return float(all(output.get(name) == value for name, value in expected.items()))
