"""Evals for admins: start a run, watch it, and see which version and model did best."""

import json
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import BaseModel, Field, ValidationError

from common.db import redis_or_none
from common.errors import GatewayError
from common.pricing import load_catalog
from control.forms import Form, log_change, problems_in, read_form
from control.login import admin_only
from control.prompts import CHANGE, Id, clean
from control.traces import page
from eval_runner.runner import EVAL_STREAM
from gateway.prompts import LIVE

# A run of 20 items asks 20 questions for each cell of the grid, and some models answer only 100
# a day for free (R1).
MAX_CELLS = 4

api = APIRouter(dependencies=[Depends(admin_only)])


class NewRun(BaseModel):
    dataset: str
    prompt: str
    team: str | None = None  # needed only when two teams have a prompt of this name
    versions: Annotated[list[Id], Field(min_length=1)]
    models: Annotated[list[str], Field(min_length=1)]


@api.post("/api/evals", status_code=201, **CHANGE)
async def start_run(request: Request, new: NewRun) -> dict[str, int]:
    db = request.app.state.db
    versions, models = sorted(set(new.versions)), list(dict.fromkeys(map(clean, new.models)))
    if len(versions) * len(models) > MAX_CELLS:
        problem = f"A run can compare at most {MAX_CELLS} pairs of a version and a model."
        raise GatewayError("invalid_request", problem)
    dataset_id = await db.fetchval("SELECT id FROM datasets WHERE name = $1", clean(new.dataset))
    if not dataset_id:
        raise GatewayError("not_found", "There is no such dataset.")
    prompts = await db.fetch(
        """
        SELECT p.id FROM prompts p JOIN teams t ON t.id = p.team_id
        WHERE p.name = $1 AND ($2::text IS NULL OR t.name = $2)
        """,
        clean(new.prompt),
        new.team and clean(new.team),
    )
    if len(prompts) > 1:
        raise GatewayError("invalid_request", "Several teams have this prompt. Send `team` too.")
    version_ids = await db.fetch(
        "SELECT id FROM prompt_versions WHERE prompt_id = $1 AND version = ANY($2)",
        prompts[0]["id"] if prompts else None,
        versions,
    )
    if len(version_ids) < len(versions):
        raise GatewayError("not_found", "There is no such prompt or version.")
    # The gateway answers an unknown name with any model, so the run would never end.
    known = await db.fetchval(
        "SELECT count(*) FROM models WHERE id = ANY($1) AND enabled AND listed", models
    )
    if known < len(models):
        raise GatewayError("invalid_request", "models: at least one of them is not in our catalog")

    run_id = await db.fetchval(
        """
        INSERT INTO eval_runs (dataset_id, prompt_version_ids, models) VALUES ($1, $2, $3)
        RETURNING id
        """,
        dataset_id,
        [row["id"] for row in version_ids],
        models,
    )
    log_change(request, f"eval run {run_id}: {new.prompt!r}, versions {versions}, models {models}")
    # Without Redis the runner finds the run by itself a few seconds later.
    job = request.app.state.redis.xadd(EVAL_STREAM, {"run": run_id})
    await redis_or_none(job, always_ask=True)
    return {"id": run_id}


# --- Pages ------------------------------------------------------------------------------------

RUNS = """
SELECT r.id, d.name AS dataset, r.status, r.error, r.models, p.id AS prompt_id, p.name AS prompt,
       to_char(r.created_at AT TIME ZONE 'Asia/Kolkata', 'DD Mon YYYY, HH24:MI') AS created,
       v.versions,
       (SELECT count(*) FROM eval_results WHERE run_id = r.id) AS done,
       (SELECT count(*) FROM dataset_items WHERE dataset_id = r.dataset_id)
           * cardinality(r.prompt_version_ids) * cardinality(r.models) AS total,
       (SELECT version FROM prompt_labels l JOIN prompt_versions ON id = l.version_id
        WHERE l.prompt_id = p.id AND label = $1) AS live
FROM eval_runs r
JOIN datasets d ON d.id = r.dataset_id
LEFT JOIN LATERAL (
    SELECT min(prompt_id) AS prompt_id, array_agg(version ORDER BY version) AS versions
    FROM prompt_versions WHERE id = ANY(r.prompt_version_ids)
) v ON true
LEFT JOIN prompts p ON p.id = v.prompt_id
"""

GRID = """
SELECT v.version, e.model, count(*) AS answers, avg(e.score) AS accuracy,
       percentile_cont(ARRAY[0.5, 0.95]) WITHIN GROUP (ORDER BY e.latency_ms) AS latency,
       avg(e.cost_inr) * 100 AS cost_100
FROM eval_results e JOIN prompt_versions v ON v.id = e.version_id
WHERE e.run_id = $1 GROUP BY e.model, v.version ORDER BY e.model, v.version
"""

ANSWERS = """
SELECT e.item_id, e.model, v.version, e.output, e.score, e.error, i.variables, i.expected
FROM eval_results e
JOIN prompt_versions v ON v.id = e.version_id
JOIN dataset_items i ON i.id = e.item_id
WHERE e.run_id = $1 ORDER BY e.item_id, e.model, v.version
"""


@api.get("/evals")
async def list_runs(request: Request) -> HTMLResponse:
    runs = await request.app.state.readonly.fetch(f"{RUNS} ORDER BY r.id DESC LIMIT 100", LIVE)
    prompts = await request.app.state.readonly.fetch(
        "SELECT p.id, p.name, t.name AS team FROM prompts p JOIN teams t ON t.id = p.team_id"
        " ORDER BY p.name, t.name"
    )
    return page(request, "evals.html", runs=runs, prompts=prompts)


@api.get("/evals/new")
async def new_run_page(request: Request, prompt: Id) -> HTMLResponse:
    return await run_page(request, prompt, {}, {})


@api.post("/evals/new", **CHANGE)
async def start_run_by_form(request: Request, prompt: Id) -> Response:
    form, found = await read_form(request), await prompt_of(request, prompt)
    try:
        new = NewRun(
            dataset=form.get("dataset", [""])[0],
            prompt=found["name"],
            team=found["team"],
            versions=form.get("versions", []),
            models=form.get("models", []),
        )
        run = await start_run(request, new)
    except ValidationError as exc:
        problems = problems_in(exc)
    except GatewayError as exc:
        problems = {"": exc.message}
    else:
        return RedirectResponse(f"/evals/{run['id']}", 303)
    answer = await run_page(request, prompt, form, problems)
    answer.status_code = 400
    return answer


async def prompt_of(request: Request, prompt_id: int) -> Any:
    prompt = await request.app.state.readonly.fetchrow(
        """
        SELECT p.id, p.name, t.name AS team,
               ARRAY(SELECT version FROM prompt_versions
                     WHERE prompt_id = p.id ORDER BY version DESC) AS versions
        FROM prompts p JOIN teams t ON t.id = p.team_id WHERE p.id = $1
        """,
        prompt_id,
    )
    if not prompt:
        raise GatewayError("not_found", "There is no such prompt.")
    return prompt


async def run_page(
    request: Request, prompt_id: int, form: Form, problems: dict[str, str]
) -> HTMLResponse:
    prompt = await prompt_of(request, prompt_id)
    datasets = await request.app.state.readonly.fetch(
        "SELECT name, (SELECT count(*) FROM dataset_items WHERE dataset_id = d.id) AS items"
        " FROM datasets d ORDER BY name"
    )
    return page(
        request,
        "new_run.html",
        p=prompt,
        datasets=datasets,
        models=await load_catalog(request.app.state.db),
        most=MAX_CELLS,
        typed={"dataset": form.get("dataset", [""])[0]},
        # A new form compares the two newest versions.
        versions=form.get("versions", []) if form else [str(v) for v in prompt["versions"][:2]],
        ticked=form.get("models", []),
        problems=problems,
    )


@api.get("/evals/{run_id}")
async def show_run(request: Request, run_id: Id) -> HTMLResponse:
    db = request.app.state.readonly
    run = await db.fetchrow(f"{RUNS} WHERE r.id = $2", LIVE, run_id)
    if not run:
        raise GatewayError("not_found", "There is no such run.")
    grid = await db.fetch(GRID, run_id)
    return page(
        request,
        "eval.html",
        run=run,
        grid=grid,
        # While it runs, or after a failure, one version may only have had the easy cases.
        best=best_of(grid) if run["status"] == "done" and grid else None,
        rows=disagreements(await db.fetch(ANSWERS, run_id)),
    )


def best_of(grid: list[Any]) -> Any:
    """The most right answers. Between equals the cheaper one, and then the faster one."""
    return min(
        grid, key=lambda cell: (-cell["accuracy"], cell["cost_100"] or Decimal(0), cell["latency"])
    )


def disagreements(answers: list[Any]) -> list[dict[str, Any]]:
    """The questions that one model answered differently with different versions.

    Only the fields that count are compared. Two messages to a customer are never the same.
    """
    rows: dict[tuple[int, str], dict[str, Any]] = {}
    for answer in answers:
        expected, output = json.loads(answer["expected"]), json.loads(answer["output"] or "null")
        given = {name: output.get(name) for name in expected} if isinstance(output, dict) else None
        row = rows.setdefault(
            (answer["item_id"], answer["model"]),
            {
                "item": answer["item_id"],
                "model": answer["model"],
                "question": in_words(json.loads(answer["variables"])),
                "expected": in_words(expected),
                "answers": {},
            },
        )
        row["answers"][answer["version"]] = {
            "text": answer["error"] if given is None else in_words(given),
            "right": answer["score"] == 1,
        }
    return [row for row in rows.values() if len({a["text"] for a in row["answers"].values()}) > 1]


def in_words(fields: dict[str, Any]) -> str:
    """Texts first and as they are, then everything else as JSON: "partial · 225"."""
    texts = [value for value in fields.values() if isinstance(value, str)]
    others = [value for value in fields.values() if not isinstance(value, str)]
    return " · ".join([*texts, *(json.dumps(value, ensure_ascii=False) for value in others)])
