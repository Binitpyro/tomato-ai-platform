"""The admin pages against real stores. Forms are filled in and sent as a browser without
JavaScript does it: with exactly the fields that the page has."""

import asyncio
import logging
import re
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from decimal import Decimal
from html.parser import HTMLParser
from urllib.parse import urlencode

import asyncpg
import httpx
import pytest
from pydantic import SecretStr
from redis.asyncio import Redis

import control.login
import control.prompts
import control.teams
from common.config import IST, Settings
from common.db import create_pool
from common.errors import GatewayError
from control.dashboard import open_readonly
from control.main import app
from eval_runner.refunds import store_once
from gateway.auth import Caller, KeyStore, hash_key
from gateway.prompts import CONFIG_CHANNEL

pytestmark = pytest.mark.integration

ADMIN = ("admin", "let-me-in")
EVIL = "<script>alert(1)</script>"
GROQ, GROQ_2 = "groq/gpt-oss-20b", "groq/gpt-oss-120b"
GEMINI = "gemini/gemini-3.5-flash-lite"


class Forms(HTMLParser):
    """The forms of a page: for each address the fields that a browser would send now."""

    def __init__(self, html: str) -> None:
        super().__init__()
        self.found: dict[str, dict[str, list[str]]] = {}
        self.fields: dict[str, list[str]] = {}
        self.area = self.choice = None
        self.feed(html)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        now = dict(attrs)
        name, value = now.get("name"), now.get("value") or ""
        if tag == "form":
            self.fields = self.found[now.get("action", "")] = {}
        elif tag == "input" and (now.get("type") != "checkbox" or "checked" in now):
            self.fields.setdefault(name, []).append(value)
        elif tag == "textarea":
            self.area, self.fields[name] = name, [""]
        elif tag == "select":
            self.choice = name
        elif tag == "option" and self.choice:
            if "selected" in now or self.choice not in self.fields:  # the first one is the default
                self.fields[self.choice] = [value]

    def handle_data(self, data: str) -> None:
        if self.area:
            self.fields[self.area][0] += data

    def handle_endtag(self, tag: str) -> None:
        if tag == "textarea":
            # Browsers drop the first line break and send all others as two characters.
            text = self.fields[self.area][0].removeprefix("\n")
            self.fields[self.area], self.area = [text.replace("\n", "\r\n")], None
        elif tag == "select":
            self.choice = None


async def send(
    admin: httpx.AsyncClient, page: str | httpx.Response, action: str, **typed
) -> httpx.Response:
    """Open a page, or take one that is open already, fill in some fields and press the button."""
    if isinstance(page, str):
        page = await admin.get(page)
    fields = Forms(page.text).found[action]
    assert not set(typed) - set(fields) - {"models", "versions"}, "the page has no such field"
    fields = fields | typed
    return await admin.post(
        action,
        content=urlencode(fields, doseq=True),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )


@pytest.fixture
async def pool(db, empty_db_settings) -> AsyncIterator[asyncpg.Pool]:
    pool = await create_pool(empty_db_settings.database_url)
    yield pool
    await pool.close()


@pytest.fixture
async def admin(pool, redis, empty_db_settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    app.state.settings = empty_db_settings.model_copy(
        update={"admin_password": SecretStr(ADMIN[1]), "viewer_password": SecretStr("look")}
    )
    app.state.db, app.state.redis = pool, redis
    async with await open_readonly(empty_db_settings) as app.state.readonly:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://test", auth=ADMIN
        ) as client:
            yield client


@pytest.fixture
async def shop(admin) -> dict:
    """A team, as the API returned it: with `id` and `api_key`."""
    answer = await admin.post("/api/teams", json={"name": "shop", "rpm": 7})
    assert answer.status_code == 201, answer.text
    return answer.json()


async def caller(pool: asyncpg.Pool, key: str) -> Caller:
    """What the gateway makes of a key."""
    return await KeyStore(pool).caller(f"Bearer {key}")


async def details(admin: httpx.AsyncClient, team: dict) -> dict:
    return (await admin.get(f"/api/teams/{team['id']}")).raise_for_status().json()


def shown_key(answer: httpx.Response) -> str:
    [key] = set(re.findall(r"tomato-[0-9a-f]{48}", answer.text))
    return key


# --- Teams ------------------------------------------------------------------------------------


async def test_a_new_team_and_its_key_are_made_in_one_form(admin, pool, db):
    answer = await send(
        admin, "/teams/new", "/teams", name=" Food  court ", rpm="12", budget_inr_month="99.5",
        blocked_topics="politics\r\n\r\ncricket", cache_enabled="off",
    )  # fmt: skip
    assert answer.status_code == 200
    assert answer.headers["cache-control"] == "no-store"
    key = shown_key(answer)
    found = await caller(pool, key)
    assert (found.team_name, found.kind, found.rpm) == ("Food court", "normal", 12)
    assert (found.budget_inr_month, found.budget_tokens_month) == (Decimal("99.5"), None)
    assert (found.blocked_topics, found.cache_enabled) == (["politics", "cricket"], False)
    # Only its hash and its first characters are stored, and no other page has the key.
    row = await db.fetchrow("SELECT * FROM api_keys")
    assert (row["key_hash"], row["prefix"]) == (hash_key(key), key[:12])
    assert key not in str(dict(row))
    page = await admin.get(f"/teams/{found.team_id}")
    assert key not in page.text and key[:12] in page.text


async def test_a_form_with_a_mistake_comes_back_with_what_was_typed(admin, db):
    answer = await send(
        admin, "/teams/new", "/teams", name=f"{EVIL}\0", rpm="many", budget_inr_month="-5",
        budget_tokens_month="9" * 400, blocked_topics="\r\n one\r\ntwo", cache_enabled="off",
    )  # fmt: skip
    assert answer.status_code == 400
    assert EVIL not in answer.text and "&lt;script&gt;" in answer.text
    fields = Forms(answer.text).found["/teams"]
    assert (fields["rpm"], fields["budget_inr_month"]) == (["many"], ["-5"])
    assert (fields["blocked_topics"], fields["cache_enabled"]) == (["\r\n one\r\ntwo"], ["off"])
    # Each message belongs to its field, and browsers put the cursor into the first one.
    for field, words in (
        ("rpm", "whole number"),
        ("budget_inr_month", "0 or more"),
        ("budget_tokens_month", "or less"),
    ):
        tag = re.search(f'<input id="{field}"[^>]*>', answer.text)[0]
        assert 'aria-invalid="true" autofocus' in tag and f'aria-describedby="{field}-about"' in tag
        about = re.search(f'<p class="note" id="{field}-about">(.*?)</p>', answer.text)[1]
        assert words in about
    assert answer.text.count("autofocus") == 3
    assert await db.fetchval("SELECT count(*) FROM teams") == 0


async def test_a_name_belongs_to_one_team(admin, shop, db):
    assert (await admin.post("/api/teams", json={"name": " shop"})).status_code == 409
    answer = await send(admin, "/teams/new", "/teams", name="shop")
    assert (answer.status_code, "taken already" in answer.text) == (409, True)
    assert await db.fetchval("SELECT count(*) FROM api_keys") == 1  # and there is no stray key


async def test_the_list_shows_use_and_hides_the_teams_of_the_hook(admin, shop, db, redis):
    now = datetime.now(IST)
    await db.execute("UPDATE teams SET budget_inr_month = 10")
    await db.execute(
        "INSERT INTO teams (name, kind) SELECT 'hook-' || n, 'hook' FROM generate_series(1, 60) n"
    )
    await db.execute("INSERT INTO teams (name, kind) VALUES ('100% evals_', 'eval')")
    await redis.set(f"spend:{shop['id']}:{now:%Y%m}", 2_500_000)
    for number, days in enumerate((0, 0, 400)):
        # Not current_date, which is the day in London: until 05:30 it is yesterday in India.
        await db.execute("SELECT create_trace_partition($1)", now.date() - timedelta(days=days))
        await db.execute(
            "INSERT INTO traces (trace_id, started_at, team_id, latency_ms, status)"
            " VALUES ($1, now() - make_interval(days => $2), $3, 1, 'ok')",
            f"t{number}", days, shop["id"],
        )  # fmt: skip

    async def names(**query) -> list[str]:
        found = (await admin.get("/api/teams", params=query)).json()
        return [team["name"] for team in found["teams"]] + ["more"] * found["more"]

    assert await names() == ["100% evals_", "shop"]
    first = await names(kind="hook")
    second = await names(kind="hook", number=2)
    assert (len(first), first[-1], len(second)) == (51, "more", 10)
    assert len({*first[:-1], *second}) == 60
    assert await names(kind="all", name="HO") == [*(await names(kind="all", name="ho"))]
    # % and _ are letters like all others.
    assert await names(name="0%") == ["100% evals_"] and await names(name="%o") == []
    assert await names(name="\0 shop ") == ["shop"]

    page = (await admin.get("/teams")).text
    row = page[page.index(">shop<") :]
    assert "₹2.50" in row and "₹10.00" in row and "25%" in row
    assert re.findall(r'<td class="number">(\d+)</td>', row) == ["2", "1"]  # requests, keys
    page = (await admin.get("/teams?kind=hook&name=hook")).text
    assert 'href="?name=hook&amp;kind=hook&amp;number=2"' in page
    assert "Previous" in (await admin.get("/teams?kind=hook&number=2")).text
    for bad in ("number=0", "number=99999999999999999999", "kind=x", "number=x"):
        assert (await admin.get(f"/teams?{bad}")).status_code == 400, bad
        assert (await admin.get(f"/api/teams?{bad}")).status_code == 400, bad


async def test_the_page_of_a_team_shows_its_use(admin, shop, db, redis):
    now = datetime.now(IST)
    await db.execute("UPDATE teams SET budget_inr_month = 0, budget_tokens_month = 1000")
    await redis.set(f"tok:{shop['id']}:{now:%Y%m}", 1500)
    await redis.hset(f"cache:stats:{shop['id']}", mapping={"hits": 3, "misses": 1})
    page = (await admin.get(f"/teams/{shop['id']}")).text
    assert "a budget of 0 blocks everything" in page
    assert "150% of 1,000" in page and "used up" in page
    assert "75%" in page and "3 answers from the cache" in page
    assert 'href="/traces?team=shop"' in page
    assert (await admin.get("/teams/999")).status_code == 404
    assert (await admin.get("/teams/99999999999")).status_code == 400


async def test_every_setting_reaches_the_gateway(admin, shop, pool):
    answer = await send(
        admin, f"/teams/{shop['id']}", f"/teams/{shop['id']}",
        routing_policy="best", budget_inr_month="0", budget_tokens_month=" 5000 ",
        blocked_topics="politics", cache_enabled="off", cache_threshold="0.9", cache_ttl_s="60",
    )  # fmt: skip
    assert (answer.status_code, answer.headers["location"]) == (303, f"/teams/{shop['id']}?saved=1")
    found = await caller(pool, shop["api_key"])
    assert found.routing_policy == "best"
    assert (found.budget_inr_month, found.budget_tokens_month) == (0, 5000)
    assert (found.blocked_topics, found.cache_enabled, found.cache_ttl_s) == (
        ["politics"], False, 60,
    )  # fmt: skip
    assert found.cache_threshold == pytest.approx(0.9)
    page = await admin.get(answer.headers["location"])
    assert "Saved." in page.text and "within a second" in page.text
    fields = Forms(page.text).found[f"/teams/{shop['id']}"]
    # `real` would show 0.8999999761581421, and an empty field would mean "no limit".
    assert (fields["cache_threshold"], fields["budget_inr_month"]) == (["0.9"], ["0"])

    await send(admin, page, f"/teams/{shop['id']}", budget_inr_month="", budget_tokens_month="")
    found = await caller(pool, shop["api_key"])
    assert (found.budget_inr_month, found.budget_tokens_month) == (None, None)
    assert found.routing_policy == "best"


async def test_a_field_that_is_not_sent_stays_as_it_is(admin, shop, pool):
    """Above all the budget: missing must not mean "no limit"."""
    version = (await details(admin, shop))["version"]
    url = f"/api/teams/{shop['id']}"
    answer = await admin.patch(url, json={"version": version, "budget_inr_month": 5})
    assert answer.json() == {"id": shop["id"], "live_within_s": 1}
    version = (await details(admin, shop))["version"]
    await admin.post(f"/teams/{shop['id']}", content=f"version={version}&routing_policy=fastest")
    found = await caller(pool, shop["api_key"])
    assert (found.budget_inr_month, found.routing_policy) == (5, "fastest")


# --- Two admins at once -----------------------------------------------------------------------


async def test_the_second_of_two_admins_sees_what_the_first_one_saved(admin, shop, pool):
    url = f"/teams/{shop['id']}"
    first = second = await admin.get(url)  # both have the page open
    assert (await send(admin, first, url, budget_inr_month="5")).status_code == 303
    answer = await send(admin, second, url, routing_policy="best")
    assert answer.status_code == 409
    assert "Somebody else changed this" in answer.text
    assert "Now saved: 5" in answer.text and "Now saved: cheapest" in answer.text
    assert answer.text.count("Now saved") == 2  # nothing about the fields that are equal
    found = await caller(pool, shop["api_key"])
    assert (found.budget_inr_month, found.routing_policy) == (5, "cheapest")
    # Having seen that, the second one may insist. The page still has what was typed.
    assert (await send(admin, answer, url, budget_inr_month="5")).status_code == 303
    found = await caller(pool, shop["api_key"])
    assert (found.budget_inr_month, found.routing_policy) == (5, "best")


async def test_a_typing_error_does_not_hide_the_change_of_the_other_admin(admin, shop, pool):
    url = f"/teams/{shop['id']}"
    mine = await admin.get(url)
    await send(admin, url, url, budget_inr_month="5")
    mine = await send(admin, mine, url, cache_ttl_s="long")
    assert mine.status_code == 400
    assert (await send(admin, mine, url, cache_ttl_s="60")).status_code == 409
    assert (await caller(pool, shop["api_key"])).budget_inr_month == 5


async def test_of_many_changes_at_the_same_moment_one_wins(admin, shop):
    version = (await details(admin, shop))["version"]
    url = f"/api/teams/{shop['id']}"
    answers = await asyncio.gather(
        *(admin.patch(url, json={"version": version, "cache_ttl_s": n}) for n in range(8))
    )
    assert sorted(answer.status_code for answer in answers) == [200] + [409] * 7
    winner = next(n for n, answer in enumerate(answers) if answer.status_code == 200)
    assert (await details(admin, shop))["cache_ttl_s"] == winner


async def test_the_same_holds_for_keys_and_routes(admin, shop, pool):
    page_url = f"/teams/{shop['id']}"
    key = (await details(admin, shop))["keys"][0]
    url = f"{page_url}/keys/{key['id']}"
    old = await admin.get(page_url)
    assert (await send(admin, page_url, url, rpm="3")).status_code == 303
    typo = await send(admin, old, url, rpm="x")
    assert (typo.status_code, "whole number" in typo.text) == (400, True)
    late = await send(admin, typo, url, rpm="4")
    assert (late.status_code, "Now saved: 3" in late.text) == (409, True)
    assert (await caller(pool, shop["api_key"])).rpm == 3
    assert (await send(admin, late, url)).status_code == 303
    assert (await caller(pool, shop["api_key"])).rpm == 4

    body = {"name": "pinned", "models": [GROQ, GEMINI]}
    route = (await admin.post(f"/api/teams/{shop['id']}/routes", json=body)).json()
    url = f"{page_url}/routes/{route['id']}"
    old = await admin.get(url)
    assert (await send(admin, url, url, policy="best")).status_code == 303
    typo = await send(admin, old, url, name="no spaces")
    assert typo.status_code == 400
    late = await send(admin, typo, url, name="pinned", policy="fastest")
    assert (late.status_code, f"pinned, best, {GEMINI}, {GROQ}" in late.text) == (409, True)
    assert (await caller(pool, shop["api_key"])).routes["pinned"].policy == "best"
    assert (await send(admin, late, url)).status_code == 303
    assert (await caller(pool, shop["api_key"])).routes["pinned"].policy == "fastest"


# --- Keys -------------------------------------------------------------------------------------


async def test_a_key_lives_from_its_page_to_its_revocation(admin, shop, pool):
    url = f"/teams/{shop['id']}"
    before = await admin.get(url)
    answer = await send(admin, before, f"{url}/keys", rpm="5")
    assert (answer.status_code, answer.headers["cache-control"]) == (200, "no-store")
    key = shown_key(answer)
    assert (await caller(pool, key)).rpm == 5
    # A reload of that page sends the same form again, and that must not make another key.
    again = await send(admin, before, f"{url}/keys", rpm="5")
    assert (again.status_code, "No further key was made" in again.text) == (409, True)
    assert len((await details(admin, shop))["keys"]) == 2

    key_id = (await details(admin, shop))["keys"][0]["id"]
    page = await admin.get(url)
    assert f"Yes, revoke {key[:12]}" in page.text
    answer = await send(admin, page, f"{url}/keys/{key_id}/revoke")
    assert answer.status_code == 303
    with pytest.raises(GatewayError, match="revoked"):
        await caller(pool, key)
    assert (await caller(pool, shop["api_key"])).rpm == 7  # the other one works on
    revoked = (await details(admin, shop))["keys"][-1]
    sql = "SELECT revoked_at FROM api_keys WHERE id = $1"
    exactly = await pool.fetchval(sql, key_id)
    assert (revoked["id"], revoked["prefix"]) == (key_id, key[:12])
    # A second press changes nothing, and nobody can bring the key back.
    assert (await send(admin, page, f"{url}/keys/{key_id}/revoke")).status_code == 303
    assert await pool.fetchval(sql, key_id) == exactly
    late = await send(admin, page, f"{url}/keys/{key_id}", rpm="50")
    assert (late.status_code, "This key is revoked" in late.text) == (409, True)
    assert "1 revoked" in (await admin.get(url)).text


async def test_a_double_click_makes_one_key(admin, shop):
    page = await admin.get(f"/teams/{shop['id']}")
    answers = await asyncio.gather(
        *(send(admin, page, f"/teams/{shop['id']}/keys") for _ in range(4))
    )
    assert sorted(answer.status_code for answer in answers) == [200, 409, 409, 409]
    assert len((await details(admin, shop))["keys"]) == 2


async def test_a_key_is_reached_through_its_own_team_only(admin, shop, pool):
    other = (await admin.post("/api/teams", json={"name": "bank"})).json()
    key = (await details(admin, shop))["keys"][0]
    route = {"name": "a", "models": []}
    route = (await admin.post(f"/api/teams/{shop['id']}/routes", json=route)).json()
    wrong = f"/api/teams/{other['id']}"
    body = {"rpm": 1, "version": key["version"]}
    answers = [
        await admin.post(f"{wrong}/keys/{key['id']}/revoke"),
        await admin.patch(f"{wrong}/keys/{key['id']}", json=body),
        await admin.patch(f"{wrong}/routes/{route['id']}", json={"version": "1"}),
        await admin.get(f"/teams/{other['id']}/routes/{route['id']}"),
        await admin.post("/api/teams/999/keys", json={}),
        await admin.post("/api/teams/999/routes", json={"name": "a"}),
        await admin.patch("/api/teams/999", json={"version": "1"}),
    ]
    assert [answer.status_code for answer in answers] == [404] * 7
    assert (await caller(pool, shop["api_key"])).rpm == 7


# --- Routes -----------------------------------------------------------------------------------


async def test_a_route_is_made_and_changed_with_boxes(admin, shop, pool, db):
    url = f"/teams/{shop['id']}/routes"
    answer = await send(
        admin, f"{url}/new", url, name="pinned", policy="fastest", models=[GROQ, GROQ_2]
    )
    assert answer.headers["location"] == f"/teams/{shop['id']}?saved=1"
    route = (await caller(pool, shop["api_key"])).routes["pinned"]
    assert (route.policy, route.models) == ("fastest", [GROQ, GROQ_2])
    assert "Only groq can answer" in (await admin.get(f"/teams/{shop['id']}")).text

    [route_id] = [route["id"] for route in (await details(admin, shop))["routes"]]
    page = await admin.get(f"{url}/{route_id}")
    assert "Only groq can answer" in page.text
    assert sorted(Forms(page.text).found[f"{url}/{route_id}"]["models"]) == [GROQ_2, GROQ]
    await db.execute("UPDATE routes SET shadow_model = 'm', shadow_rate = 0.5, ab_split = '{}'")
    page = await admin.get(f"{url}/{route_id}")
    await send(admin, page, f"{url}/{route_id}", name="both", models=[GROQ, GEMINI])
    routes = (await caller(pool, shop["api_key"])).routes
    assert routes["both"].models == [GROQ, GEMINI] and "pinned" not in routes
    assert "can answer" not in (await admin.get(f"/teams/{shop['id']}")).text
    row = await db.fetchrow("SELECT shadow_model, shadow_rate, ab_split FROM routes")
    assert tuple(row) == ("m", 0.5, "{}")  # this belongs to the shadow and A/B traffic

    answer = await send(admin, f"{url}/new", url, name="both")
    assert (answer.status_code, "taken already" in answer.text) == (409, True)
    answer = await send(admin, f"{url}/new", url, name="auto", models=[GEMINI])
    assert (answer.status_code, "the policy of the team" in answer.text) == (400, True)
    assert Forms(answer.text).found[url]["models"] == [GEMINI]


async def test_a_route_names_models_of_the_catalog_only(admin, shop, db):
    url = f"/teams/{shop['id']}/routes"
    answer = await send(admin, f"{url}/new", url, name="a", models=[GROQ, EVIL])
    assert answer.status_code == 400
    assert EVIL not in answer.text and "Not in our catalog: &lt;script&gt;" in answer.text
    api = f"/api/teams/{shop['id']}/routes"
    warning = (await admin.post(api, json={"name": "a", "models": [GROQ]})).json()["warning"]
    assert "Only groq" in warning
    await db.execute("UPDATE models SET listed = false WHERE id = $1", GROQ)
    [route] = (await details(admin, shop))["routes"]
    assert "every request fails" in route["warning"]
    page = await admin.get(f"{url}/{route['id']}")
    assert "not in the catalog any more" in page.text
    assert (await send(admin, page, f"{url}/{route['id']}")).status_code == 400
    assert (await send(admin, page, f"{url}/{route['id']}", models=[GEMINI])).status_code == 303


# --- Prompts and evals ------------------------------------------------------------------------


async def test_a_new_version_starts_with_the_latest_text(admin, shop):
    schema = {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}
    body = {"team": "shop", "name": "helper", "template": "\nHi {{who}}.\n  Bye </textarea>"}
    prompt_id = (await admin.post("/api/prompts", json=body)).json()["id"]
    url, action = f"/prompts/{prompt_id}/versions/new", f"/prompts/{prompt_id}/versions"

    async def newest() -> tuple:
        _, versions = await control.prompts.with_versions(app_request(), prompt_id)
        return versions[0]["version"], versions[0]["template"], versions[0]["default_model"]

    def app_request():
        class Request:
            pass

        Request.app = app
        return Request

    # Unchanged, the text is the same to the letter, although browsers rewrite line breaks.
    assert (await send(admin, url, action)).headers["location"] == f"/prompts/{prompt_id}"
    assert await newest() == (2, body["template"], None)
    # A new variable needs no words about it, as long as all variables are texts.
    await send(admin, url, action, template="{{who}} {{what}}", default_model=GROQ)
    assert await newest() == (3, "{{who}} {{what}}", GROQ)
    # A schema of one's own is kept, and has to fit.
    text = str(schema).replace("'", '"')
    await send(admin, url, action, template="{{n}}", variables=text)
    page = await admin.get(url)
    assert "&#34;integer&#34;" in page.text
    for typed, words in (
        ({"template": "{{n}} {{more}}"}, "does not describe more"),
        ({"variables": "{"}, "not valid JSON"),
        ({"variables": "[" * 100_000}, "not valid JSON"),
        ({"variables": '{"properties": {"n": {"default": NaN}}}'}, "not JSON compliant"),
        ({"variables": "[1]"}, "valid dictionary"),
        ({"template": ""}, "must not be empty"),
    ):
        answer = await send(admin, page, action, **typed)
        assert (answer.status_code, words in answer.text) == (400, True), typed
        fields = Forms(answer.text).found[action]
        assert all(fields[name] == [value] for name, value in typed.items())
    assert (await newest())[0] == 4
    assert (await admin.get("/prompts/999/versions/new")).status_code == 404
    api = '{"template": "x", "variables": {"type": "object", "default": NaN}}'
    json_type = {"Content-Type": "application/json"}
    answer = await admin.post(f"/api{action}", content=api, headers=json_type)
    assert (answer.status_code, "nan" in answer.text) == (400, True)


async def test_an_eval_run_is_started_with_boxes(admin, pool, db):
    await store_once(pool)
    prompt_id = await db.fetchval("SELECT id FROM prompts")
    page = await admin.get("/evals")
    assert Forms(page.text).found["/evals/new"] == {"prompt": [str(prompt_id)]}
    url = f"/evals/new?prompt={prompt_id}"
    page = await admin.get(url)
    assert Forms(page.text).found[url]["versions"] == ["2", "1"]
    for typed, words in (
        ({}, "Choose at least one"),
        ({"versions": ["1", "2"], "models": [GROQ, GROQ_2, GEMINI]}, "at most 4 pairs"),
        ({"versions": ["9"], "models": [GROQ]}, "no such prompt or version"),
        ({"versions": ["x"], "models": [GROQ]}, "whole number"),
        ({"models": [EVIL]}, "not in our catalog"),
    ):
        answer = await send(admin, page, url, **typed)
        assert (answer.status_code, words in answer.text) == (400, True), typed
        assert EVIL not in answer.text
    assert await db.fetchval("SELECT count(*) FROM eval_runs") == 0
    answer = await send(admin, page, url, versions=["2"], models=[GEMINI, GROQ])
    run = await db.fetchrow("SELECT * FROM eval_runs")
    assert answer.headers["location"] == f"/evals/{run['id']}"
    assert run["models"] == [GEMINI, GROQ]
    for wrong, status in (("", 400), ("x", 400), ("9" * 5000, 400), ("999", 404)):
        for method in ("GET", "POST"):
            answer = await admin.request(method, "/evals/new", params={"prompt": wrong})
            assert answer.status_code == status, wrong


# --- Strangers, other websites and strange texts ----------------------------------------------


def all_routes() -> list[tuple[str, str]]:
    """Every address of the pages in this wave, taken from the app, so that none is forgotten."""
    ours = control.teams.api.routes + control.prompts.api.routes + control.evals.api.routes
    filled = [
        (method, re.sub(r"\{\w+\}", "1", route.path)) for route in ours for method in route.methods
    ]
    assert len(filled) > 30
    return filled


async def test_who_guesses_the_password_has_to_wait(admin, redis, monkeypatch):
    monkeypatch.setattr(control.login, "MAX_FAILED", 3)
    right = admin.auth
    for _ in range(5):  # a browser without a login is no guess
        admin.auth = None
        assert (await admin.get("/teams")).status_code == 401
    admin.auth = ("admin", "wrong")
    assert [(await admin.get("/teams")).status_code for _ in range(4)] == [401, 401, 401, 429]
    admin.auth = right  # or the right guess among a thousand would still get in
    blocked = await admin.get("/teams")
    assert (blocked.status_code, blocked.headers["retry-after"]) == (429, "60")
    [key] = [key async for key in redis.scan_iter("login:failed:*")]
    assert 0 < await redis.ttl(key) <= 60
    await redis.delete(key)
    # Right logins do not count, however many there are.
    assert [(await admin.get("/teams")).status_code for _ in range(5)] == [200] * 5


async def test_guesses_at_the_same_moment_are_counted_too(admin, monkeypatch):
    monkeypatch.setattr(control.login, "MAX_FAILED", 3)
    admin.auth = ("admin", "wrong")
    answers = await asyncio.gather(*(admin.get("/teams") for _ in range(20)))
    assert sorted(answer.status_code for answer in answers) == [401] * 3 + [429] * 17


async def test_the_viewer_sees_the_pages_and_changes_nothing(admin, shop, db):
    before = await db.fetch("SELECT teams, api_keys FROM teams, api_keys")
    admin.auth = ("viewer", "look")
    assert (await admin.get("/teams")).status_code == 200
    changes = [(method, path) for method, path in all_routes() if method not in ("GET", "HEAD")]
    assert len(changes) > 15
    for method, path in changes:
        answer = await admin.request(method, path)
        assert answer.status_code == 403, (method, path)
    assert await db.fetch("SELECT teams, api_keys FROM teams, api_keys") == before


async def test_strangers_see_and_change_nothing(admin, shop, db, monkeypatch):
    monkeypatch.setattr(control.login, "MAX_FAILED", 10**6)
    before = await db.fetch("SELECT teams, api_keys FROM teams, api_keys")
    for auth in (None, ("admin", "wrong"), ("", ""), ("admin\0", "let-me-in")):
        admin.auth = auth
        for method, path in all_routes():
            answer = await admin.request(method, path)
            assert answer.status_code == 401, (method, path)
            assert "shop" not in answer.text
    assert await db.fetch("SELECT teams, api_keys FROM teams, api_keys") == before


async def test_no_other_website_can_change_anything(admin, shop, db):
    before = await db.fetch("SELECT teams, api_keys FROM teams, api_keys")
    changes = [(method, path) for method, path in all_routes() if method != "GET"]
    assert len(changes) > 15
    for headers in ({"Origin": "http://evil.test"}, {"Sec-Fetch-Site": "cross-site"},
                    {"Sec-Fetch-Site": "same-site"}, {"Origin": "null"}):  # fmt: skip
        for method, path in changes:
            answer = await admin.request(method, path, headers=headers, content="name=x&rpm=1")
            assert answer.status_code == 403, (method, path)
    assert await db.fetch("SELECT teams, api_keys FROM teams, api_keys") == before


async def test_html_in_every_text_is_shown_as_text(admin, db):
    name = f"{EVIL}\"'&{{{{7*7}}}}"
    team = (
        await admin.post(
            "/api/teams", json={"name": name, "blocked_topics": [f"</textarea>{EVIL}"]}
        )
    ).json()
    await admin.post(f"/api/teams/{team['id']}/routes", json={"name": "a", "models": [GROQ]})
    pages = ["/teams", f"/teams?name={EVIL}", f"/teams/{team['id']}",
             f"/teams/{team['id']}/routes/new", f"/teams/{team['id']}/routes/1"]  # fmt: skip
    for path in pages:
        page = await admin.get(path)
        assert page.status_code == 200, path
        assert EVIL not in page.text and "&lt;script&gt;" in page.text, path
        assert "{{7*7}}" in page.text or path.endswith(EVIL), path
    answer = await send(admin, f"/teams/{team['id']}", f"/teams/{team['id']}/keys")
    assert EVIL not in answer.text and "&lt;script&gt;" in answer.text
    found = await db.fetchrow("SELECT name, blocked_topics FROM teams")
    assert tuple(found) == (name, [f"</textarea>{EVIL}"])


@pytest.mark.parametrize(
    "body",
    [
        '{"name": "a", "budget_inr_month": 1e999}',
        '{"name": "a", "budget_inr_month": NaN}',
        '{"name": "a", "cache_threshold": Infinity}',
        '{"name": "a", "rpm": ' + "9" * 5000 + "}",
        '{"name": "a", "rpm": null}',
        '{"name": "\\ud800"}',
        '{"name": "\\u0000"}',
        '{"name": 5}',
        '{"name": "a", "kind": "eval"}',
        "[]",
        "[" * 100_000,
        "",
    ],
)
async def test_a_strange_body_is_a_400(admin, db, body):
    answer = await admin.post(
        "/api/teams", content=body, headers={"Content-Type": "application/json"}
    )
    assert (answer.status_code, answer.json()["error"]["code"]) == (400, "invalid_request")
    assert await db.fetchval("SELECT count(*) FROM teams") == 0


# --- What happens around a change -------------------------------------------------------------


async def test_every_change_is_announced_after_it_is_saved_and_logged_without_the_key(
    admin, db, redis, caplog
):
    heard: list[tuple] = []

    async with redis.pubsub() as channel:
        await channel.subscribe(CONFIG_CHANNEL)

        async def announced() -> bool:
            heard.clear()
            while message := await channel.get_message(timeout=0.2):
                heard.append(message)
            return any(message["type"] == "message" for message in heard)

        # Caddy adds the address that it sees. What stands before it is the caller's invention.
        admin.headers["x-forwarded-for"] = "1.2.3.4, 10.0.0.7"
        with caplog.at_level(logging.INFO, "control.forms"):
            answer = await admin.post("/api/teams", json={"name": "a\nb", "blocked_topics": ["x"]})
            team = answer.json()
            assert await announced()
            url = f"/api/teams/{team['id']}"
            state = await details(admin, team)
            key = state["keys"][0]
            body = {
                "version": state["version"],
                "budget_inr_month": 5,
                "routing_policy": "cheapest",
            }
            await admin.patch(url, json=body)
            assert await announced()
            second = (await admin.post(f"{url}/keys", json={"rpm": 3})).json()["api_key"]
            assert await announced()
            await admin.patch(f"{url}/keys/{key['id']}", json={"rpm": 9, "version": key["version"]})
            assert await announced()
            await admin.post(f"{url}/keys/{key['id']}/revoke")
            assert await announced()
            await admin.post(f"{url}/routes", json={"name": "r", "models": [GROQ]})
            assert await announced()
            route = (await details(admin, team))["routes"][0]
            await admin.patch(
                f"{url}/routes/{route['id']}", json={"version": route["version"], "models": []}
            )
            assert await announced()
            refused = await admin.patch(url, json={"version": "1", "budget_inr_month": 6})
            assert refused.status_code == 409 and not await announced()

    assert [line.removeprefix("admin from 10.0.0.7: ") for line in caplog.messages] == [
        f"new team 'a b' with key {key['prefix']}",
        "team 'a b': budget_inr_month None -> 5",
        f"team 'a b': new key {second[:12]} with 3 requests per minute",
        f"key {key['prefix']} of team {team['id']}: rpm 60 -> 9",
        f"key {key['prefix']} of team {team['id']}: revoked",
        f"team 'a b': new route r, cheapest, {GROQ}",
        f"route r of team {team['id']}: cheapest, {GROQ} -> r, cheapest, all models",
    ]
    assert second not in caplog.text and team["api_key"] not in caplog.text


async def test_without_redis_changes_are_saved_and_the_page_says_so(admin, shop, pool):
    app.state.redis = Redis(port=1, socket_connect_timeout=0.1)
    url = f"/teams/{shop['id']}"
    page = await admin.get(url)
    assert (page.status_code, page.text.count("not available")) == (200, 2)
    assert "not available" in (await admin.get("/teams")).text
    answer = await send(admin, page, url, budget_inr_month="5")
    assert answer.headers["location"] == f"{url}?saved=30"
    assert "within 30 seconds, because Redis" in (await admin.get(f"{url}?saved=30")).text
    assert (await caller(pool, shop["api_key"])).budget_inr_month == 5


async def test_a_database_that_is_slow_with_traces_does_not_stop_an_admin(admin, shop, db):
    await db.execute("REVOKE SELECT ON traces FROM PUBLIC")
    await db.execute("ALTER TABLE traces RENAME TO gone")
    page = await admin.get(f"/teams/{shop['id']}")
    assert (page.status_code, page.text.count("not available")) == (200, 1)
