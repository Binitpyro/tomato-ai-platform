"""The prompt registry for admins: a JSON API and pages.

A version never changes. Going live, and going back, is moving a label to another version.
"""

import json
from difflib import unified_diff
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import BaseModel, Field, ValidationError, model_validator

from common.db import redis_or_none
from common.errors import GatewayError
from common.pricing import load_catalog
from control.forms import log_change, problems_in, read_form
from control.login import admin_only
from control.traces import page
from gateway.auth import CACHE_S
from gateway.guard import JsonCheck
from gateway.prompts import CONFIG_CHANNEL, LIVE, VARIABLE

MAX_TEMPLATE_CHARS = 100_000

Id = Annotated[int, Field(ge=1, lt=2**31)]  # what fits into every id and version column


def own_pages_only(request: Request) -> None:
    """Refuse a change that another website sends through the browser of an admin.

    The browser adds the admin's login to such a request by itself, but it also says where the
    request comes from. Programs like curl say nothing, and they have no login to abuse.
    """
    site, origin = request.headers.get("sec-fetch-site"), request.headers.get("origin")
    if site:  # "none" is an address that the admin typed
        ours = site in ("same-origin", "none")
    else:  # browsers send the first header with https only
        ours = origin is None or urlsplit(origin).netloc == request.headers.get("host")
    if not ours:
        raise HTTPException(403, "Changes are accepted from our own pages only.")


api = APIRouter(dependencies=[Depends(admin_only)])
CHANGE = {"dependencies": [Depends(own_pages_only)]}  # for every route that changes something


class NewVersion(BaseModel):
    template: str = Field(min_length=1, max_length=MAX_TEMPLATE_CHARS)
    variables: dict[str, Any] | None = None  # a JSON schema. Left out: every variable is a text
    default_model: str | None = Field(default=None, min_length=1, max_length=200)

    @model_validator(mode="after")
    def _variables_fit_the_template(self) -> "NewVersion":
        names = sorted(set(VARIABLE.findall(self.template)))
        if self.variables is None:
            self.variables = {
                "type": "object",
                "properties": {name: {"type": "string"} for name in names},
                "required": names,
            }
        try:
            JsonCheck(self.variables)  # the same rules as for the schema of an answer
        except GatewayError as exc:
            raise ValueError(exc.message.replace("response_format", "variables")) from None
        described = self.variables.get("properties", {})
        if missing := [name for name in names if name not in described]:
            raise ValueError(f"variables: the schema does not describe {', '.join(missing)}")
        # Postgres does not know NaN, which Python reads and writes as if it were JSON.
        if "\0" in self.template or "\\u0000" in json.dumps(self.variables, allow_nan=False):
            raise ValueError("Postgres cannot store a zero byte")
        return self


class NewPrompt(NewVersion):
    team: str
    # It has to fit into a header and an address, and evals write "<team>/<prompt>".
    name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")


class Promotion(BaseModel):
    version: Id
    label: Literal["production", "staging"] = LIVE


LIST = """
SELECT p.id, t.name AS team, p.name,
       (SELECT max(version) FROM prompt_versions WHERE prompt_id = p.id) AS latest,
       (SELECT coalesce(jsonb_object_agg(label, version), '{}')
        FROM prompt_labels l JOIN prompt_versions v ON v.id = l.version_id
        WHERE l.prompt_id = p.id) AS labels
FROM prompts p JOIN teams t ON t.id = p.team_id
"""

VERSIONS = """
SELECT version, template, variables, default_model,
       to_char(created_at AT TIME ZONE 'Asia/Kolkata', 'DD Mon YYYY, HH24:MI') AS created,
       ARRAY(SELECT label FROM prompt_labels WHERE version_id = v.id ORDER BY label) AS labels
FROM prompt_versions v WHERE prompt_id = $1 ORDER BY version DESC
"""


async def add_version(db: asyncpg.Connection, prompt_id: int, new: NewVersion) -> int:
    return await db.fetchval(
        """
        INSERT INTO prompt_versions (prompt_id, version, template, variables, default_model)
        SELECT $1, coalesce(max(version), 0) + 1, $2, $3, $4
        FROM prompt_versions WHERE prompt_id = $1
        RETURNING version
        """,
        prompt_id,
        new.template,
        new.variables,
        new.default_model,
    )


async def move_label(request: Request, prompt_id: int, to: Promotion) -> dict[str, Any]:
    """Make a version live. All gateway workers use it within a second."""
    async with request.app.state.db.acquire() as db, db.transaction():
        moved = await db.fetchval(
            """
            INSERT INTO prompt_labels (prompt_id, label, version_id)
            SELECT prompt_id, $2, id FROM prompt_versions WHERE prompt_id = $1 AND version = $3
            ON CONFLICT (prompt_id, label) DO UPDATE SET version_id = EXCLUDED.version_id
            RETURNING version_id
            """,
            prompt_id,
            to.label,
            to.version,
        )
        if not moved:
            raise GatewayError("not_found", "There is no such prompt or version.")
        await db.execute("DELETE FROM cache_entries WHERE prompt_id = $1", prompt_id)
    log_change(request, f"prompt {prompt_id}: {to.label} is version {to.version}")
    # Only now, because whoever hears it reads the label at once.
    told = await redis_or_none(
        request.app.state.redis.publish(CONFIG_CHANNEL, f"prompt {prompt_id}"), always_ask=True
    )
    # Without Redis the workers notice when their memory runs out.
    return {
        "id": prompt_id,
        "label": to.label,
        "version": to.version,
        "live_within_s": CACHE_S if told is None else 1,
    }


# --- The JSON API -----------------------------------------------------------------------------


@api.get("/api/prompts")
async def prompts(request: Request) -> list[dict[str, Any]]:
    rows = await request.app.state.db.fetch(f"{LIST} ORDER BY team, name")
    return [dict(row) for row in rows]


@api.post("/api/prompts", status_code=201, **CHANGE)
async def create_prompt(request: Request, new: NewPrompt) -> dict[str, Any]:
    """A prompt with its version 1. No version is live before somebody promotes it."""
    async with request.app.state.db.acquire() as db, db.transaction():
        team_id = await db.fetchval("SELECT id FROM teams WHERE name = $1", clean(new.team))
        if not team_id:
            raise GatewayError("not_found", "There is no such team.")
        prompt_id = await db.fetchval(
            "INSERT INTO prompts (team_id, name) VALUES ($1, $2) ON CONFLICT DO NOTHING"
            " RETURNING id",
            team_id,
            new.name,
        )
        if not prompt_id:
            problem = "This team has a prompt of that name. Add a version to it instead."
            raise GatewayError("invalid_request", problem)
        version = await add_version(db, prompt_id, new)
    log_change(request, f"prompt {prompt_id}: new, {new.name!r} of team {new.team!r}")
    return {"id": prompt_id, "version": version}


@api.post("/api/prompts/{prompt_id}/versions", status_code=201, **CHANGE)
async def create_version(request: Request, prompt_id: Id, new: NewVersion) -> dict[str, Any]:
    async with request.app.state.db.acquire() as db, db.transaction():
        # The lock makes two admins wait for each other, or both would get the same number.
        if not await db.fetchval("SELECT id FROM prompts WHERE id = $1 FOR UPDATE", prompt_id):
            raise GatewayError("not_found", "There is no such prompt.")
        version = await add_version(db, prompt_id, new)
    log_change(request, f"prompt {prompt_id}: new version {version}")
    return {"id": prompt_id, "version": version}


@api.post("/api/prompts/{prompt_id}/promote", **CHANGE)
async def promote(request: Request, prompt_id: Id, to: Promotion) -> dict[str, Any]:
    return await move_label(request, prompt_id, to)


# --- Pages ------------------------------------------------------------------------------------


@api.get("/prompts")
async def list_prompts(request: Request) -> HTMLResponse:
    rows = await request.app.state.readonly.fetch(f"{LIST} ORDER BY team, name")
    rows = [dict(row) | {"live": json.loads(row["labels"]).get(LIVE)} for row in rows]
    return page(request, "prompts.html", rows=rows)


@api.get("/prompts/{prompt_id}")
async def show_prompt(request: Request, prompt_id: Id) -> HTMLResponse:
    prompt, versions = await with_versions(request, prompt_id)
    return page(request, "prompt.html", p=prompt, versions=versions, live=LIVE)


@api.get("/prompts/{prompt_id}/diff")
async def show_difference(request: Request, prompt_id: Id, old: Id, new: Id) -> HTMLResponse:
    prompt, versions = await with_versions(request, prompt_id)
    texts = {version["version"]: as_lines(version) for version in versions}
    if old not in texts or new not in texts:
        raise GatewayError("not_found", "There is no such version.")
    # With more context than there are lines, so the whole text is shown. The first three lines
    # are the header of a patch file.
    lines = list(unified_diff(texts[old], texts[new], n=len(texts[old]), lineterm=""))[3:]
    return page(
        request, "difference.html", p=prompt, lines=lines, old=old, new=new, numbers=sorted(texts)
    )


@api.post("/prompts/{prompt_id}/promote", **CHANGE)
async def promote_by_button(request: Request, prompt_id: Id, version: Id) -> RedirectResponse:
    """The version is in the address, so the button needs no JavaScript and no form parser."""
    await move_label(request, prompt_id, Promotion(version=version))
    return RedirectResponse(f"/prompts/{prompt_id}", 303)  # so a reload does not promote again


@api.get("/prompts/{prompt_id}/versions/new")
async def new_version_page(request: Request, prompt_id: Id) -> HTMLResponse:
    """The form starts with the newest version."""
    prompt, versions = await with_versions(request, prompt_id)
    latest = versions[0]
    typed = {name: latest[name] or "" for name in ("template", "variables", "default_model")}
    # Left empty when it only says that every variable is a text. Otherwise whoever adds a
    # variable to the text would have to describe it here too.
    if NewVersion(template=typed["template"]).variables == json.loads(typed["variables"]):
        typed["variables"] = ""
    return await version_page(request, prompt, versions, typed)


@api.post("/prompts/{prompt_id}/versions", **CHANGE)
async def create_version_by_form(request: Request, prompt_id: Id) -> Response:
    form = await read_form(request)
    fields = ("template", "variables", "default_model")
    typed = {name: clean(form.get(name, [""])[0]) for name in fields}
    try:
        schema = typed["variables"].strip()
        new = NewVersion.model_validate(
            {
                "template": typed["template"],
                "variables": json.loads(schema) if schema else None,
                "default_model": typed["default_model"].strip() or None,
            }
        )
    except ValidationError as exc:
        problems = problems_in(exc)
        if "" in problems:  # the text and the variables do not fit together
            problems["variables"] = problems.pop("").removeprefix("variables: ")
    except (ValueError, RecursionError):
        problems = {"variables": "This is not valid JSON."}
    else:
        await create_version(request, prompt_id, new)
        return RedirectResponse(f"/prompts/{prompt_id}", 303)
    answer = await version_page(request, *await with_versions(request, prompt_id), typed, problems)
    answer.status_code = 400
    return answer


async def version_page(
    request: Request,
    prompt: asyncpg.Record,
    versions: list[dict[str, Any]],
    typed: dict[str, str],
    problems: dict[str, str] | None = None,
) -> HTMLResponse:
    return page(
        request,
        "new_version.html",
        p=prompt,
        number=versions[0]["version"] + 1,
        typed=typed,
        problems=problems or {},
        models=await load_catalog(request.app.state.db),
    )


async def with_versions(
    request: Request, prompt_id: int
) -> tuple[asyncpg.Record, list[dict[str, Any]]]:
    prompt = await request.app.state.readonly.fetchrow(f"{LIST} WHERE p.id = $1", prompt_id)
    if not prompt:
        raise GatewayError("not_found", "There is no such prompt.")
    versions = [dict(row) for row in await request.app.state.readonly.fetch(VERSIONS, prompt_id)]
    for version in versions:
        schema = json.loads(version["variables"])
        version["variables"] = json.dumps(schema, indent=2, ensure_ascii=False)
    return prompt, versions


def as_lines(version: dict[str, Any]) -> list[str]:
    """Everything that can differ between two versions."""
    model = version["default_model"] or "none"
    text = f"{version['template']}\n\nDefault model: {model}\nVariables: {version['variables']}"
    return text.splitlines()


def clean(text: str) -> str:
    return text.replace("\0", "")
