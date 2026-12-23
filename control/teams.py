"""Teams, keys, budgets, limits and routes for admins: a JSON API and pages.

Every change goes through change(): write to Postgres, then tell all gateway workers. They ask
Postgres again at their next request, so it counts within a second.

Two admins at once: whoever changes something says which version of the row they have seen. The
version is `xmin`, a hidden column in which Postgres notes the last change of every row. If somebody
else was faster, nothing is written and the answer is a 409.
"""

import logging
import secrets
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError

from common.config import IST
from common.db import give_up_after, redis_or_none
from common.errors import GatewayError
from common.pricing import ModelInfo, load_catalog
from control.dashboard import QUERY_LIMIT_S
from control.forms import Form, log_change, problems_in, read_form
from control.login import admin_only
from control.prompts import CHANGE, Id
from control.traces import page
from gateway.auth import CACHE_S, hash_key
from gateway.budgets import MILLION
from gateway.hooks import MAX_BUDGET_INR, MAX_RPM, MAX_TOPIC_LENGTH, MAX_TOPICS, clean_text
from gateway.prompts import CONFIG_CHANNEL

log = logging.getLogger(__name__)

PAGE = 50
MAX_TOKENS = 10**15  # the budget script in Redis counts in doubles, exact up to 9 * 10**15
MAX_CACHE_TTL_S = 30 * 24 * 3600

# Teams of the public test hook come in hundreds, so the list leaves them out unless asked.
KINDS = {"ours": ["normal", "eval"], "hook": ["hook"], "all": ["normal", "eval", "hook"]}

api = APIRouter(dependencies=[Depends(admin_only)])


# --- What may be sent -------------------------------------------------------------------------


def one_line(text: str) -> str:
    """Without zero bytes, which Postgres cannot store, and without line breaks."""
    return " ".join(clean_text(text).split())


def clean_name(name: str) -> str:
    name = one_line(name)
    if not 1 <= len(name) <= 100:
        raise ValueError("A name has 1 to 100 characters.")
    return name


def clean_topics(topics: list[str]) -> list[str]:
    topics = [topic for topic in dict.fromkeys(map(one_line, topics)) if topic]
    # Every request of the team is compared with every topic.
    if len(topics) > MAX_TOPICS:
        raise ValueError(f"At most {MAX_TOPICS} topics.")
    if any(len(topic) > MAX_TOPIC_LENGTH for topic in topics):
        raise ValueError(f"A topic may have at most {MAX_TOPIC_LENGTH} characters.")
    return topics


Policy = Literal["cheapest", "fastest", "best"]
Rpm = Annotated[int, Field(ge=0, le=int(MAX_RPM))]


class Body(BaseModel):
    # A typing error in the name of a field must not look like a change that worked.
    model_config = ConfigDict(extra="forbid")


class TeamSettings(Body):
    """The names match the columns, and the defaults are those of the table."""

    routing_policy: Policy = "cheapest"
    # None means no limit, and 0 blocks everything.
    budget_inr_month: (
        Annotated[Decimal, Field(ge=0, le=MAX_BUDGET_INR, decimal_places=6)] | None
    ) = None
    budget_tokens_month: Annotated[int, Field(ge=0, le=MAX_TOKENS)] | None = None
    blocked_topics: Annotated[list[str], AfterValidator(clean_topics)] = []
    cache_enabled: bool = True
    cache_threshold: Annotated[
        float, Field(ge=0, le=1, allow_inf_nan=False), AfterValidator(lambda value: round(value, 4))
    ] = 0.9
    cache_ttl_s: Annotated[int, Field(ge=0, le=MAX_CACHE_TTL_S)] = 3600


class NewTeam(TeamSettings):
    name: Annotated[str, AfterValidator(clean_name)]
    rpm: Rpm = 60  # of its first key


class TeamChange(TeamSettings):
    """Only the fields that are sent change."""

    version: str


class NewKey(Body):
    rpm: Rpm = 60
    # Pages send it, so that a reload or a double click does not make a second key.
    version: str | None = None


class KeyChange(Body):
    rpm: Rpm
    version: str


def not_auto(name: str) -> str:
    # Callers send "auto" when they want the policy of the team.
    if name == "auto":
        raise ValueError("`auto` means the policy of the team, so a route cannot have this name.")
    return name


# It has to fit into a header.
RouteName = Annotated[
    str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$"), AfterValidator(not_auto)
]


class RouteSettings(Body):
    policy: Policy = "cheapest"
    models: list[str] = []  # empty means all


class NewRoute(RouteSettings):
    name: RouteName


class RouteChange(RouteSettings):
    """Only the fields that are sent change."""

    name: RouteName = ""
    version: str


# --- Writing: the JSON API, which the forms use too -------------------------------------------


class Refused(HTTPException):
    """A change that was not made. `field` is where the page shows the message."""

    def __init__(self, field: str, message: str, status: int = 409) -> None:
        super().__init__(status, message)
        self.field = field


async def change(request: Request, what: str, sql: str, *values: Any) -> dict[str, Any]:
    """Write one change and make all gateway workers use it. `what` goes into the log.

    The statement returns an id, or nothing when the row is not the one that the admin has seen.
    """
    try:
        done = await request.app.state.db.fetchval(sql, *values)
    except asyncpg.UniqueViolationError:
        raise Refused("name", "This name is taken already.") from None
    if done is None:
        problem = "Somebody else changed this meanwhile. Look at what is saved now, then try again."
        raise Refused("version", problem)
    log_change(request, what)
    # Only now, because whoever hears it reads Postgres at once.
    told = await redis_or_none(
        request.app.state.redis.publish(CONFIG_CHANNEL, "admin"), always_ask=True
    )
    # Without Redis the workers notice when their memory runs out.
    return {"id": done, "live_within_s": CACHE_S if told is None else 1}


def new_key() -> tuple[str, str, str]:
    """A key, and the two things that we store of it: its hash and its first characters."""
    key = f"tomato-{secrets.token_hex(24)}"
    return key, hash_key(key), key[:12]


@api.post("/api/teams", status_code=201, **CHANGE)
async def create_team(request: Request, new: NewTeam) -> dict[str, Any]:
    key, key_hash, prefix = new_key()
    done = await change(
        request,
        f"new team {new.name!r} with key {prefix}",
        # One statement, so there is never a team without its key.
        """
        WITH team AS (
            INSERT INTO teams (name, routing_policy, budget_inr_month, budget_tokens_month,
                               blocked_topics, cache_enabled, cache_threshold, cache_ttl_s)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8) RETURNING id
        )
        INSERT INTO api_keys (team_id, key_hash, prefix, rpm) SELECT id, $9, $10, $11 FROM team
        RETURNING team_id
        """,
        new.name,
        *(getattr(new, name) for name in TeamSettings.model_fields),
        key_hash,
        prefix,
        new.rpm,
    )
    return done | {"api_key": key}


@api.patch("/api/teams/{team_id}", **CHANGE)
async def change_team(request: Request, team_id: Id, new: TeamChange) -> dict[str, Any]:
    old = await team_of(request, team_id)
    sent = new.model_dump(exclude_unset=True, exclude={"version"})
    changes = [f"{name} {old[name]} -> {sent[name]}" for name in sent if sent[name] != old[name]]
    # In the order of the model, which is also the order of $3 to $9.
    values = {name: old[name] for name in TeamSettings.model_fields} | sent
    return await change(
        request,
        f"team {old['name']!r}: {', '.join(changes) or 'nothing new'}",
        """
        UPDATE teams SET routing_policy = $3, budget_inr_month = $4, budget_tokens_month = $5,
               blocked_topics = $6, cache_enabled = $7, cache_threshold = $8, cache_ttl_s = $9
        WHERE id = $1 AND xmin::text = $2 RETURNING id
        """,
        team_id,
        new.version,
        *values.values(),
    )


@api.post("/api/teams/{team_id}/keys", status_code=201, **CHANGE)
async def create_key(request: Request, team_id: Id, new: NewKey) -> dict[str, Any]:
    team = await team_of(request, team_id)
    key, key_hash, prefix = new_key()
    done = await change(
        request,
        f"team {team['name']!r}: new key {prefix} with {new.rpm} requests per minute",
        # The UPDATE changes nothing but the version, so the same form does not work twice.
        """
        WITH team AS (
            UPDATE teams SET name = name
            WHERE id = $1 AND ($2::text IS NULL OR xmin::text = $2) RETURNING id
        )
        INSERT INTO api_keys (team_id, key_hash, prefix, rpm) SELECT id, $3, $4, $5 FROM team
        RETURNING id
        """,
        team_id,
        new.version,
        key_hash,
        prefix,
        new.rpm,
    )
    return done | {"api_key": key}


@api.patch("/api/teams/{team_id}/keys/{key_id}", **CHANGE)
async def change_key(request: Request, team_id: Id, key_id: Id, new: KeyChange) -> dict[str, Any]:
    key = await key_of(request, team_id, key_id)
    if key["revoked"]:
        raise Refused("", "This key is revoked, so its limit does not matter any more.")
    return await change(
        request,
        f"key {key['prefix']} of team {team_id}: rpm {key['rpm']} -> {new.rpm}",
        """
        UPDATE api_keys SET rpm = $3
        WHERE id = $1 AND xmin::text = $2 AND revoked_at IS NULL RETURNING id
        """,
        key_id,
        new.version,
        new.rpm,
    )


@api.post("/api/teams/{team_id}/keys/{key_id}/revoke", **CHANGE)
async def revoke_key(request: Request, team_id: Id, key_id: Id) -> dict[str, Any]:
    """For good. It asks for no version, because a key that is in the wrong hands must go now."""
    key = await key_of(request, team_id, key_id)
    return await change(
        request,
        f"key {key['prefix']} of team {team_id}: revoked",
        "UPDATE api_keys SET revoked_at = coalesce(revoked_at, now()) WHERE id = $1 RETURNING id",
        key_id,
    )


@api.post("/api/teams/{team_id}/routes", status_code=201, **CHANGE)
async def create_route(request: Request, team_id: Id, new: NewRoute) -> dict[str, Any]:
    team = await team_of(request, team_id)
    warning = warning_of(new.models, await known(request, new.models))
    done = await change(
        request,
        f"team {team['name']!r}: new route {new.name}, {new.policy}, {in_words(new.models)}",
        "INSERT INTO routes (team_id, name, policy, candidate_models) VALUES ($1, $2, $3, $4)"
        " RETURNING id",
        team_id,
        new.name,
        new.policy,
        new.models,
    )
    return done | {"warning": warning}


@api.patch("/api/teams/{team_id}/routes/{route_id}", **CHANGE)
async def change_route(
    request: Request, team_id: Id, route_id: Id, new: RouteChange
) -> dict[str, Any]:
    old = await route_of(request, team_id, route_id)
    if old["in_test"]:
        problem = (
            "An A/B test runs on this route, and a change would spoil it. Stop the test first."
        )
        raise Refused("", problem)
    to = old | new.model_dump(exclude_unset=True)
    warning = warning_of(to["models"], await known(request, to["models"]))
    done = await change(
        request,
        f"route {old['name']} of team {team_id}: {old['policy']}, {in_words(old['models'])}"
        f" -> {to['name']}, {to['policy']}, {in_words(to['models'])}",
        """
        UPDATE routes SET name = $3, policy = $4, candidate_models = $5
        WHERE id = $1 AND xmin::text = $2 RETURNING id
        """,
        route_id,
        new.version,
        to["name"],
        to["policy"],
        to["models"],
    )
    return done | {"warning": warning}


async def known(request: Request, models: list[str]) -> dict[str, ModelInfo]:
    """The catalog, after checking that all these models are in it."""
    catalog = await load_catalog(request.app.state.db)
    if unknown := [model for model in models if model not in catalog]:
        problem = f"Not in our catalog: {', '.join(map(clean_text, unknown))}"
        raise Refused("models", problem, 400)
    return catalog


def warning_of(models: list[str], catalog: dict[str, ModelInfo]) -> str | None:
    """A route never leaves its list of models, so the list decides who can step in."""
    providers = {catalog[model].provider for model in models if model in catalog}
    if not models or len(providers) > 1:
        return None
    if not providers:
        return "None of its models is in the catalog any more, so every request fails."
    return f"Only {providers.pop()} can answer. Nobody can take over when it fails."


def in_words(models: list[str]) -> str:
    return ", ".join(models) or "all models"


# --- Reading ----------------------------------------------------------------------------------

# From the pool that may write, because the read-only role must not see api_keys. `real` has about
# seven digits, and 0.9 would come back as 0.899999976158142.
TEAMS = """
SELECT id, xmin::text AS version, name, kind, routing_policy, budget_inr_month,
       budget_tokens_month, blocked_topics, cache_enabled,
       round(cache_threshold::numeric, 4)::float8 AS cache_threshold, cache_ttl_s,
       (SELECT count(*) FROM api_keys
        WHERE team_id = teams.id AND revoked_at IS NULL) AS active_keys
FROM teams
"""

LIST = f"""{TEAMS}
WHERE kind = ANY($1) AND position(lower($2) IN lower(name)) > 0
ORDER BY lower(name), id LIMIT $3 OFFSET $4
"""

# Working keys first. Our own eval team gets a new key at every start, hence the limit.
KEYS = """
SELECT id, xmin::text AS version, prefix, rpm,
       to_char(created_at AT TIME ZONE 'Asia/Kolkata', 'DD Mon YYYY, HH24:MI') AS created,
       to_char(revoked_at AT TIME ZONE 'Asia/Kolkata', 'DD Mon YYYY, HH24:MI') AS revoked
FROM api_keys WHERE team_id = $1 AND ($2::bigint IS NULL OR id = $2)
ORDER BY revoked_at DESC NULLS FIRST, id DESC LIMIT 200
"""

ROUTES = """
SELECT id, xmin::text AS version, name, policy, candidate_models AS models,
       coalesce(ab_split ? 'model' AND NOT ab_split ? 'ended_at', false) AS in_test
FROM routes WHERE team_id = $1 AND ($2::bigint IS NULL OR id = $2) ORDER BY name
"""

TODAY = """
SELECT team_id, count(*) AS requests FROM traces
WHERE team_id = ANY($1) AND started_at >= $2 GROUP BY team_id
"""


async def rows_of(request: Request, sql: str, *values: Any) -> list[dict[str, Any]]:
    return [dict(row) for row in await request.app.state.db.fetch(sql, *values)]


async def team_of(request: Request, team_id: int) -> dict[str, Any]:
    if rows := await rows_of(request, f"{TEAMS} WHERE id = $1", team_id):
        return rows[0]
    raise GatewayError("not_found", "There is no such team.")


async def key_of(request: Request, team_id: int, key_id: int) -> dict[str, Any]:
    if rows := await rows_of(request, KEYS, team_id, key_id):
        return rows[0]
    raise GatewayError("not_found", "This team has no such key.")


async def route_of(request: Request, team_id: int, route_id: int) -> dict[str, Any]:
    if rows := await rows_of(request, ROUTES, team_id, route_id):
        return rows[0]
    raise GatewayError("not_found", "This team has no such route.")


async def with_usage(request: Request, teams: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Add what each team has used. None means that the store behind it did not answer."""
    if not teams:
        return []
    ids, now = [team["id"] for team in teams], datetime.now(IST)
    # The counters that the gateway compares with the budgets.
    names = [f"{kind}:{team}:{now:%Y%m}" for kind in ("spend", "tok") for team in ids]
    counters = await redis_or_none(request.app.state.redis.mget(names))
    # A team without a counter has spent nothing.
    used = [None] * len(names) if counters is None else [int(value or 0) for value in counters]
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    query = request.app.state.readonly.fetch(TODAY, ids, midnight)
    try:
        today = dict(await give_up_after(QUERY_LIMIT_S + 1, query))
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError) as exc:
        log.warning("No number of requests today: %s", type(exc).__name__)
        today = None
    return [
        team
        | {
            "spent_inr_month": None if money is None else Decimal(money) / MILLION,
            "spent_tokens_month": tokens,
            "requests_today": None if today is None else today.get(team["id"], 0),
        }
        for team, money, tokens in zip(teams, used[: len(ids)], used[len(ids) :], strict=True)
    ]


@api.get("/api/teams/{team_id}")
async def details_of(request: Request, team_id: Id) -> dict[str, Any]:
    """Everything about one team, for its page and for the API."""
    team = (await with_usage(request, [await team_of(request, team_id)]))[0]
    catalog = await load_catalog(request.app.state.db)
    routes = await rows_of(request, ROUTES, team_id, None)
    stats = await redis_or_none(request.app.state.redis.hgetall(f"cache:stats:{team_id}")) or {}
    hits, misses = int(stats.get("hits", 0)), int(stats.get("misses", 0))
    return team | {
        "cache_hits": hits,
        "cache_hit_rate": hits / (hits + misses) if hits + misses else None,
        "keys": await rows_of(request, KEYS, team_id, None),
        "routes": [route | {"warning": warning_of(route["models"], catalog)} for route in routes],
    }


Kind = Literal["ours", "hook", "all"]
PageNumber = Annotated[int, Field(ge=1, le=10**6)]


@api.get("/api/teams")
async def find_teams(
    request: Request, name: str = "", kind: Kind = "ours", number: PageNumber = 1
) -> dict[str, Any]:
    """One page of teams, sorted by name. `name` is any part of it."""
    # One more than fits, to know whether there is a next page.
    values = KINDS[kind], one_line(name), PAGE + 1, (number - 1) * PAGE
    teams = await rows_of(request, LIST, *values)
    return {"teams": await with_usage(request, teams[:PAGE]), "more": len(teams) > PAGE}


# --- Pages ------------------------------------------------------------------------------------
#
# A form that is refused comes back as the same page: `typed` is what the fields show, and
# `problems` says what is wrong with which field. After a success the browser is sent to the team,
# so that a reload does not send the form again.
#
# A form also carries the version that the admin has seen, and after a typing error it still has to
# be that one. Only after a 409 it is the new version, because then the page shows what is saved
# now, and whoever sends the form again has seen it.


def first(form: Form, *names: str) -> dict[str, str]:
    """The fields that take one value. One that was not sent is left out, and then nothing changes:
    otherwise a budget that got lost on the way would mean "no limit"."""
    return {name: form[name][0] for name in names if name in form}


def as_settings(form: Form) -> dict[str, Any]:
    """The settings of a team as our models want them."""
    sent: dict[str, Any] = first(form, *TeamSettings.model_fields)
    for budget in ("budget_inr_month", "budget_tokens_month"):
        if budget in sent:
            sent[budget] = sent[budget].strip() or None  # an empty field means no limit
    if "blocked_topics" in sent:
        sent["blocked_topics"] = sent["blocked_topics"].splitlines()
    return sent


def as_typed(settings: dict[str, Any]) -> dict[str, str]:
    """The settings of a team as texts for the fields of the form."""

    def text(value: Any) -> str:
        match value:
            case None:
                return ""
            case bool():
                return "on" if value else "off"
            case list():
                return "\n".join(value)
            case Decimal():
                return f"{value.normalize():f}"  # 20 and not 20.000000
        return str(value)

    return {name: text(settings[name]) for name in TeamSettings.model_fields}


@api.get("/teams")
async def list_teams(
    request: Request, name: str = "", kind: Kind = "ours", number: PageNumber = 1
) -> HTMLResponse:
    found = await find_teams(request, name, kind, number)
    return page(request, "teams.html", **found, wanted=name, kind=kind, number=number)


@api.get("/teams/new")
async def new_team_page(request: Request) -> HTMLResponse:
    typed = as_typed(TeamSettings().model_dump()) | {"name": "", "rpm": "60"}
    return page(request, "new_team.html", typed=typed, problems={})


@api.post("/teams", **CHANGE)
async def create_team_by_form(request: Request) -> HTMLResponse:
    form = await read_form(request)
    try:
        new = NewTeam.model_validate(as_settings(form) | first(form, "name", "rpm"))
        done = await create_team(request, new)
    except (ValidationError, Refused) as exc:
        typed = as_typed(TeamSettings().model_dump()) | {"name": "", "rpm": ""}
        typed |= first(form, *typed)
        return refused(page(request, "new_team.html", typed=typed, problems=problems_of(exc)), exc)
    return key_page(request, done["id"], new.name, done)


@api.get("/teams/{team_id}")
async def show_team(request: Request, team_id: Id, saved: int | None = None) -> HTMLResponse:
    return await team_page(request, team_id, saved=saved)


@api.post("/teams/{team_id}", **CHANGE)
async def change_team_by_form(request: Request, team_id: Id) -> Response:
    form = await read_form(request)
    try:
        new = TeamChange.model_validate(as_settings(form) | first(form, "version"))
        done = await change_team(request, team_id, new)
    except (ValidationError, Refused) as exc:
        typed, problems = first(form, *TeamSettings.model_fields, "version"), problems_of(exc)
        if "version" in problems:
            del typed["version"]
            now = as_typed(await team_of(request, team_id))
            problems |= {
                name: f"Now saved: {now[name] or 'empty'}"
                for name, value in typed.items()
                if value.strip() != now[name]
            }
        return refused(await team_page(request, team_id, typed, problems), exc)
    return back_to_team(team_id, done)


@api.post("/teams/{team_id}/keys", **CHANGE)
async def create_key_by_form(request: Request, team_id: Id) -> HTMLResponse:
    form = await read_form(request)
    try:
        new = NewKey.model_validate(first(form, "rpm", "version"))
        done = await create_key(request, team_id, new)
    except (ValidationError, Refused) as exc:
        problems = problems_of(exc)
        if "version" in problems:
            problems = {
                "rpm": "This form was sent before, or somebody else changed the team. No further"
                " key was made. Look at the list above."
            }
        typed = {"rpm-new": form.get("rpm", [""])[0]}
        problems = {"rpm-new": next(iter(problems.values()))}
        return refused(await team_page(request, team_id, typed, problems), exc)
    return key_page(request, team_id, (await team_of(request, team_id))["name"], done)


@api.post("/teams/{team_id}/keys/{key_id}", **CHANGE)
async def change_key_by_form(request: Request, team_id: Id, key_id: Id) -> Response:
    form = await read_form(request)
    try:
        new = KeyChange.model_validate(first(form, "rpm", "version"))
        done = await change_key(request, team_id, key_id, new)
    except (ValidationError, Refused) as exc:
        field, problems = f"rpm-{key_id}", problems_of(exc)
        typed = {field: form.get("rpm", [""])[0]}
        if "version" in problems:
            now = (await key_of(request, team_id, key_id))["rpm"]
            problems = {"rpm": f"Somebody else changed it meanwhile. Now saved: {now}"}
        else:
            typed |= {f"version-{key_id}": form.get("version", [""])[0]}
        # Each key has such a field, so they are told apart by the id. "" is the top of the page.
        problems = {name and field: text for name, text in problems.items()}
        return refused(await team_page(request, team_id, typed, problems), exc)
    return back_to_team(team_id, done)


@api.post("/teams/{team_id}/keys/{key_id}/revoke", **CHANGE)
async def revoke_key_by_form(request: Request, team_id: Id, key_id: Id) -> RedirectResponse:
    return back_to_team(team_id, await revoke_key(request, team_id, key_id))


@api.get("/teams/{team_id}/routes/new")
async def new_route_page(request: Request, team_id: Id) -> HTMLResponse:
    return await route_page(request, team_id, None, {"name": "", "policy": "cheapest"}, [])


@api.get("/teams/{team_id}/routes/{route_id}")
async def show_route(request: Request, team_id: Id, route_id: Id) -> HTMLResponse:
    route = await route_of(request, team_id, route_id)
    return await route_page(request, team_id, route, route, route["models"])


@api.post("/teams/{team_id}/routes", **CHANGE)
async def create_route_by_form(request: Request, team_id: Id) -> Response:
    return await save_route(request, team_id, None)


@api.post("/teams/{team_id}/routes/{route_id}", **CHANGE)
async def change_route_by_form(request: Request, team_id: Id, route_id: Id) -> Response:
    return await save_route(request, team_id, route_id)


async def save_route(request: Request, team_id: int, route_id: int | None) -> Response:
    form = await read_form(request)
    # A browser sends nothing at all when no box is ticked, and that means all models.
    sent = first(form, "name", "policy") | {"models": form.get("models", [])}
    try:
        if route_id is None:
            done = await create_route(request, team_id, NewRoute.model_validate(sent))
        else:
            new = RouteChange.model_validate(sent | first(form, "version"))
            done = await change_route(request, team_id, route_id, new)
    except (ValidationError, Refused) as exc:
        now = await route_of(request, team_id, route_id) if route_id else None
        problems = problems_of(exc)
        typed = {"name": "", "policy": "cheapest"} | sent
        if now and "version" in problems:
            saved = f"{now['name']}, {now['policy']}, {in_words(now['models'])}"
            problems["version"] += f" Now saved: {saved}"
        elif now:
            now["version"] = form.get("version", [""])[0]
        return refused(
            await route_page(request, team_id, now, typed, sent["models"], problems), exc
        )
    return back_to_team(team_id, done)


def problems_of(exc: ValidationError | Refused) -> dict[str, str]:
    return problems_in(exc) if isinstance(exc, ValidationError) else {exc.field: exc.detail}


def refused(answer: HTMLResponse, exc: ValidationError | Refused) -> HTMLResponse:
    answer.status_code = exc.status_code if isinstance(exc, Refused) else 400
    return answer


def back_to_team(team_id: int, done: dict[str, Any]) -> RedirectResponse:
    return RedirectResponse(f"/teams/{team_id}?saved={done['live_within_s']}", 303)


def key_page(request: Request, team_id: int, team: str, done: dict[str, Any]) -> HTMLResponse:
    """The only time that anybody sees this key. page() forbids the browser to keep it."""
    return page(request, "key.html", team_id=team_id, team=team, done=done)


async def team_page(
    request: Request,
    team_id: int,
    typed: dict[str, str] | None = None,
    problems: dict[str, str] | None = None,
    saved: int | None = None,
) -> HTMLResponse:
    team = await details_of(request, team_id)
    typed = as_typed(team) | {"version": team["version"], "rpm-new": "60"} | (typed or {})
    return page(request, "team.html", t=team, typed=typed, problems=problems or {}, saved=saved)


async def route_page(
    request: Request,
    team_id: int,
    route: dict[str, Any] | None,
    typed: dict[str, Any],
    ticked: list[str],
    problems: dict[str, str] | None = None,
) -> HTMLResponse:
    catalog = await load_catalog(request.app.state.db)
    return page(
        request,
        "route.html",
        team=await team_of(request, team_id),
        route=route,
        typed=typed,
        ticked=ticked,
        catalog=catalog,
        # Models that have left the catalog stay visible, or they would vanish without a word.
        gone=[model for model in (route or {"models": []})["models"] if model not in catalog],
        warning=warning_of(ticked, catalog),
        problems=problems or {},
    )
