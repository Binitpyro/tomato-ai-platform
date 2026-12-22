"""The prompt registry against real stores: the admin's side, and what the gateway makes of it."""

import asyncio
from collections.abc import AsyncIterator

import asyncpg
import httpx
import pytest
from pydantic import SecretStr
from redis.asyncio import Redis

import gateway.auth
import gateway.prompts
from common.config import Settings
from common.db import create_pool
from common.errors import GatewayError
from common.schemas import PromptRef
from control.dashboard import open_readonly
from control.main import app
from gateway.auth import KeyStore, hash_key
from gateway.prompts import CONFIG_CHANNEL, PromptStore, forgetting

pytestmark = pytest.mark.integration

ADMIN = ("admin", "let-me-in")
KEY = "tomato-registry-test"


@pytest.fixture
async def pool(db, empty_db_settings) -> AsyncIterator[asyncpg.Pool]:
    pool = await create_pool(empty_db_settings.database_url)
    await db.execute("INSERT INTO teams (name) VALUES ('shop'), ('bank')")
    await db.execute(
        "INSERT INTO api_keys (team_id, key_hash, prefix, rpm)"
        " SELECT id, $1, 'x', 60 FROM teams WHERE name = 'shop'",
        hash_key(KEY),
    )
    yield pool
    await pool.close()


@pytest.fixture
async def admin(pool, redis, empty_db_settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    """The real control plane, without its start-up code, which would use the usual stores."""
    app.state.settings = empty_db_settings.model_copy(
        update={"admin_password": SecretStr(ADMIN[1])}
    )
    app.state.db, app.state.redis = pool, redis
    async with await open_readonly(empty_db_settings) as app.state.readonly:
        transport = httpx.ASGITransport(app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test", auth=ADMIN
        ) as client:
            yield client


async def create(admin: httpx.AsyncClient, *templates: str, team: str = "shop") -> int:
    body = {"team": team, "name": "helper", "template": templates[0]}
    prompt_id = (await admin.post("/api/prompts", json=body)).raise_for_status().json()["id"]
    for number, template in enumerate(templates[1:], start=2):
        url = f"/api/prompts/{prompt_id}/versions"
        answer = (await admin.post(url, json={"template": template})).raise_for_status()
        assert answer.json() == {"id": prompt_id, "version": number}
    return prompt_id


async def promote(admin: httpx.AsyncClient, prompt_id: int, version: int, **more) -> httpx.Response:
    body = {"version": version, **more}
    return await admin.post(f"/api/prompts/{prompt_id}/promote", json=body)


async def shop(pool) -> gateway.auth.Caller:
    return await KeyStore(pool).caller(f"Bearer {KEY}")


# --- The admin's side -------------------------------------------------------------------------


async def test_a_version_goes_live_and_back_by_moving_its_label(admin, pool):
    prompt_id = await create(admin, "one", "two")
    caller, store = await shop(pool), PromptStore(pool)

    async def text(**which) -> str:
        store.forget()
        return (await store.get(caller, PromptRef(id="helper", **which))).template

    with pytest.raises(GatewayError, match="no such"):  # nothing is live by itself
        await text()
    for version, expected in ((1, "one"), (2, "two"), (1, "one")):
        answer = await promote(admin, prompt_id, version)
        assert answer.json() == {
            "id": prompt_id, "label": "production", "version": version, "live_within_s": 1,
        }  # fmt: skip
        assert await text() == expected
    await promote(admin, prompt_id, 2, label="staging")
    assert (await text(), await text(label="staging")) == ("one", "two")
    assert (await text(version=2), await text(version=1)) == ("two", "one")
    for which in ({"version": 3}, {"version": 0}, {"version": 10**30}, {"label": "x\0"}):
        with pytest.raises(GatewayError, match="no such"):
            await text(**which)

    listed = (await admin.get("/api/prompts")).json()
    assert listed == [
        {"id": prompt_id, "team": "shop", "name": "helper", "latest": 2,
         "labels": {"production": 1, "staging": 2}}
    ]  # fmt: skip


async def test_a_prompt_belongs_to_one_team(admin, db, pool):
    await promote(admin, await create(admin, "of the shop"), 1)
    await promote(admin, await create(admin, "of the bank", team="bank"), 1)
    caller = await shop(pool)
    assert (await PromptStore(pool).get(caller, PromptRef(id="helper"))).template == "of the shop"
    with pytest.raises(GatewayError):
        await PromptStore(pool).get(caller, PromptRef(id="bank/helper"))
    await db.execute(
        "DELETE FROM prompts p USING teams t WHERE t.id = p.team_id AND t.name = 'shop'"
    )
    with pytest.raises(GatewayError):  # the bank still has one
        await PromptStore(pool).get(caller, PromptRef(id="helper"))
    await db.execute("UPDATE teams SET kind = 'eval' WHERE name = 'shop'")
    caller = await shop(pool)
    found = await PromptStore(pool).get(caller, PromptRef(id="bank/helper"))
    assert found.template == "of the bank"


async def test_promoting_deletes_the_cached_answers_of_this_prompt_only(admin, db):
    first = await create(admin, "a", "b")
    second = await create(admin, "a", team="bank")
    for prompt_id in (first, second, None):
        await db.execute(
            "INSERT INTO cache_entries (team_id, exact_hash, context_hash, entity_sig, response,"
            " prompt_id, expires_at) SELECT id, 'h', 'c', '', '{}', $1, now() + '1 hour'"
            " FROM teams WHERE name = 'shop'",
            prompt_id,
        )
    assert (await promote(admin, first, 9)).status_code == 404  # and then nothing is deleted
    assert await db.fetchval("SELECT count(*) FROM cache_entries") == 3
    await promote(admin, first, 2)
    left = await db.fetch("SELECT prompt_id FROM cache_entries ORDER BY prompt_id")
    assert [row[0] for row in left] == [second, None]


async def test_versions_created_at_once_get_different_numbers(admin):
    prompt_id = await create(admin, "one")
    url = f"/api/prompts/{prompt_id}/versions"
    answers = await asyncio.gather(*(admin.post(url, json={"template": "x"}) for _ in range(8)))
    assert sorted(answer.json()["version"] for answer in answers) == list(range(2, 10))


@pytest.mark.parametrize(
    ("path", "body", "status"),
    [
        ("/api/prompts", {"team": "nobody", "name": "a", "template": "x"}, 404),
        ("/api/prompts", {"team": "shop", "name": "helper", "template": "x"}, 400),
        ("/api/prompts", {"team": "shop", "name": "a/b", "template": "x"}, 400),
        ("/api/prompts", {"team": "shop", "name": "a", "template": "x" * 100_001}, 400),
        ("/api/prompts/999/versions", {"template": "x"}, 404),
        ("/api/prompts/999/promote", {"version": 1}, 404),
        ("/api/prompts/99999999999/promote", {"version": 1}, 400),
        ("/api/prompts/1/promote", {"version": 99999999999}, 400),
        ("/api/prompts/1/promote", {"version": 1, "label": "live"}, 400),
    ],
)
async def test_what_does_not_fit_is_refused(admin, path, body, status):
    await create(admin, "one")
    assert (await admin.post(path, json=body)).status_code == status


async def test_admins_only_and_from_our_own_pages_only(admin):
    prompt_id = await create(admin, "one", "two")
    pages = ["/prompts", f"/prompts/{prompt_id}", f"/prompts/{prompt_id}/diff?old=1&new=2"]
    changes = [f"/prompts/{prompt_id}/promote?version=2", "/api/prompts", "/api/evals"]
    changes += [f"/api/prompts/{prompt_id}/{what}" for what in ("versions", "promote")]
    evil = {"Origin": "http://evil.test"}
    for path in changes:
        assert (await admin.post(path, json={}, headers=evil)).status_code == 403, path
    admin.auth = None
    for path in [*pages, "/api/prompts", "/evals", "/evals/1"]:
        assert (await admin.get(path)).status_code == 401, path
    for path in changes:
        assert (await admin.post(path, json={})).status_code == 401, path


async def test_the_pages_show_html_as_text(admin):
    evil = "<script>alert(1)</script> {{name}} {{ 7 * 7 }}"
    prompt_id = await create(admin, evil, f"{evil}\nSecond line")
    await promote(admin, prompt_id, 1)
    pages = [f"/prompts/{prompt_id}", f"/prompts/{prompt_id}/diff?old=1&new=2"]
    for path in pages:
        answer = await admin.get(path)
        assert answer.status_code == 200
        assert "<script>alert" not in answer.text
        assert "&lt;script&gt;alert(1)&lt;/script&gt; {{name}} {{ 7 * 7 }}" in answer.text
        assert answer.headers["cache-control"] == "no-store"
    assert '<div class="added"><i>+</i>Second line</div>' in answer.text
    assert (await admin.get(f"{pages[0]}/diff?old=1&new=3")).status_code == 404
    same = await admin.get(f"{pages[0]}/diff?old=1&new=1")
    assert "They are the same." in same.text


async def test_the_button_promotes_and_leads_back_to_the_prompt(admin):
    prompt_id = await create(admin, "one", "two")
    await promote(admin, prompt_id, 1)
    page = (await admin.get(f"/prompts/{prompt_id}")).text
    assert "Promote version 2" in page and "Promote version 1" not in page
    answer = await admin.post(f"/prompts/{prompt_id}/promote?version=2")
    assert (answer.status_code, answer.headers["location"]) == (303, f"/prompts/{prompt_id}")
    page = (await admin.get(f"/prompts/{prompt_id}")).text
    assert "Promote version 1" in page and "Promote version 2" not in page
    assert "version 2" in (await admin.get("/prompts")).text


async def test_a_promotion_counts_without_redis_too(admin, pool):
    prompt_id = await create(admin, "one")
    app.state.redis = Redis(port=1, socket_connect_timeout=0.1)
    answer = await promote(admin, prompt_id, 1)
    assert answer.json()["live_within_s"] == 30
    found = await PromptStore(pool).get(await shop(pool), PromptRef(id="helper"))
    assert found.version == 1


# --- Live within a second ---------------------------------------------------------------------


async def until(condition, seconds: float) -> None:
    async with asyncio.timeout(seconds):
        while not await condition():  # noqa: ASYNC110 - it asks Redis or Postgres
            await asyncio.sleep(0.02)


async def test_every_worker_hears_of_a_promotion_within_a_second(admin, pool, redis):
    """Two workers, each with its own memory and its own connection."""
    prompt_id = await create(admin, "one", "two")
    await promote(admin, prompt_id, 1)
    caller = await shop(pool)
    workers = [PromptStore(pool), PromptStore(pool)]

    async def all_have(version: int) -> bool:
        found = [await store.get(caller, PromptRef(id="helper")) for store in workers]
        return all(prompt.version == version for prompt in found)

    async with forgetting(redis, workers[0].forget), forgetting(redis, workers[1].forget):

        async def both_listen() -> bool:
            return (await redis.pubsub_numsub(CONFIG_CHANNEL))[0][1] == 2

        await until(both_listen, 5)
        for version in (2, 1, 2):
            await promote(admin, prompt_id, version)
            await until(lambda version=version: all_have(version), 1)


async def test_keys_are_forgotten_too(pool, db, redis):
    keys = KeyStore(pool)
    assert (await keys.caller(f"Bearer {KEY}")).rpm == 60
    async with forgetting(redis, keys.forget):
        await db.execute("UPDATE api_keys SET rpm = 5")

        async def is_new() -> bool:
            await redis.publish(CONFIG_CHANNEL, "keys")
            return (await keys.caller(f"Bearer {KEY}")).rpm == 5

        await until(is_new, 1)


async def test_after_a_lost_connection_everything_is_forgotten(redis, monkeypatch):
    """A message may have been missed meanwhile, so coming back counts as one."""
    monkeypatch.setattr(gateway.prompts, "RETRY_S", 0.05)
    forgotten = []
    async with forgetting(redis, lambda: forgotten.append(1)):

        async def count_is(count: int) -> bool:
            return len(forgotten) >= count

        await until(lambda: count_is(1), 5)  # the first subscription
        await asyncio.sleep(0.2)
        assert len(forgotten) == 1
        for times in (2, 3):
            assert await redis.client_kill_filter(_type="pubsub") >= 1
            await until(lambda times=times: count_is(times), 5)
        before = len(forgotten)
        await redis.publish(CONFIG_CHANNEL, "x")
        await until(lambda: count_is(before + 1), 1)


async def test_listening_goes_on_until_redis_is_there(monkeypatch):
    monkeypatch.setattr(gateway.prompts, "RETRY_S", 0.01)
    attempts = []

    class Away:
        def pubsub(self):
            attempts.append(1)
            raise ConnectionRefusedError

    async def tried_often() -> bool:
        return len(attempts) > 3

    async with forgetting(Away(), lambda: None):
        await until(tried_often, 2)
