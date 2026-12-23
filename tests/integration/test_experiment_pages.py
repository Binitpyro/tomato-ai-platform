"""The page of an experiment against real stores: its figures, its forms and its verdict."""

import json
from datetime import datetime, timedelta

import asyncpg
import httpx
import pytest

from common.config import IST
from tests.integration.test_admin_pages import (  # noqa: F401 - fixtures
    EVIL,
    GEMINI,
    GROQ,
    GROQ_2,
    Forms,
    admin,
    caller,
    pool,
    send,
    shop,
)
from tests.integration.test_dashboard_pages import add_trace, attempt

pytestmark = pytest.mark.integration

ROUTE = "refunds"


@pytest.fixture
async def url(admin, shop) -> str:  # noqa: F811
    """The address of the experiment page of a route with two models."""
    body = {"name": ROUTE, "models": [GROQ, GROQ_2]}
    made = await admin.post(f"/api/teams/{shop['id']}/routes", json=body)
    return f"/experiments/{made.json()['id']}"


async def report(admin: httpx.AsyncClient, url: str) -> dict:  # noqa: F811
    return (await admin.get(f"/api{url}")).raise_for_status().json()


async def start(admin: httpx.AsyncClient, url: str, **typed) -> httpx.Response:  # noqa: F811
    return await send(admin, url, f"{url}/test", **({"model": GEMINI} | typed))


async def set_test(db: asyncpg.Connection, needed: int, hours_ago: float = 2, **more) -> datetime:
    """A test that began some time ago, so that requests can lie in it."""
    began = datetime.now(IST) - timedelta(hours=hours_ago)
    test = {"model": GEMINI, "share": 0.5, "started_at": began.isoformat(), "needed": needed}
    test |= {"error_rate": 0.05, "change_by": 0.05} | more
    await db.execute("UPDATE routes SET ab_split = $1", json.dumps(test))
    return began


class Traffic:
    """Writes requests of one team as the trace worker does, one second apart."""

    def __init__(self, db: asyncpg.Connection, team: int, at: datetime) -> None:
        self.db, self.team, self.at, self.number = db, team, at, 0

    async def add(self, arm: str | None, times: int = 1, vote: int | None = None, **fields) -> None:
        asked = GEMINI if arm == "b" else GROQ
        for _ in range(times):
            self.number += 1
            trace_id = f"{self.number:032x}"
            row = {
                "team_id": self.team,
                "route": ROUTE,
                "ab_arm": arm,
                "attempts": [attempt(asked)],
            }
            row["cost_inr"] = 0.02 if arm == "b" else 0.01
            at = self.at + timedelta(seconds=self.number)
            await add_trace(self.db, trace_id, at, **(row | fields))
            if vote:
                sql = "INSERT INTO feedback (team_id, trace_id, score) VALUES ($1, $2, $3)"
                await self.db.execute(sql, self.team, trace_id, vote)


SAVED = {"fallback": True, "attempts": [attempt(GEMINI, "timeout"), attempt(GROQ)]}
BROKEN = {"status": "error", "http_status": 502, "error_code": "provider_unavailable"}


# ---------------------------------------------------------------- the figures of an A/B test


async def test_the_figures_of_both_arms(admin, shop, url, db):  # noqa: F811
    traffic = Traffic(db, shop["id"], await set_test(db, needed=20))
    await traffic.add("a", 9, latency_ms=100)
    await traffic.add("a", latency_ms=300, vote=1)
    await traffic.add("a", vote=-1, latency_ms=100)
    await traffic.add("a", **BROKEN, latency_ms=9000)  # not the time of an answer
    await traffic.add("b", 6, latency_ms=200, vote=1)
    await traffic.add("b", 2, latency_ms=200, **SAVED)  # the customer had an answer, but not from B
    await traffic.add("b", **BROKEN)

    test = (await report(admin, url))["test"]
    a, b = test["a"], test["b"]
    assert (a["requests"], a["failed"], a["votes"], a["thumbs_up"]) == (12, 1, 2, 1)
    assert (b["requests"], b["failed"], b["votes"], b["thumbs_up"]) == (9, 3, 6, 6)
    assert a["latency"] == pytest.approx([100, 200]) and b["latency"] == [200, 200]
    assert (float(a["cost_1000"]), float(b["cost_1000"])) == (10, 20)
    assert test["errors"]["found"] == pytest.approx(3 / 9 - 1 / 12)
    assert test["thumbs"]["found"] == pytest.approx(0.5)
    # 10 for each arm are planned. A has them, and B lacks one: that is 2 requests at 50%.
    assert test["verdict"] == "Too early: about 2 more requests are needed."
    page = (await admin.get(url)).text
    assert test["verdict"] in page and "33%" in page and "₹20.00" in page
    assert "Do not decide early" in page

    await traffic.add("b", vote=1)
    assert (await report(admin, url))["test"]["verdict"] == "No clear difference."


async def test_what_does_not_count(admin, shop, url, db):  # noqa: F811
    began = await set_test(db, needed=10)
    traffic = Traffic(db, shop["id"], began)
    await traffic.add("a", cache_hit=True, attempts=[])
    await traffic.add("a", attempts=[], status="error", http_status=429)
    await traffic.add("a", status="partial", error_code="client_disconnected")
    await traffic.add(None)
    await traffic.add("a", route="another")
    await traffic.add("a", team_id=shop["id"] + 1)
    traffic.at = began - timedelta(hours=1)
    await traffic.add("a")
    # B was paused, so nobody asked it: this says nothing about B.
    traffic.at = began
    await traffic.add("b", 3, attempts=[attempt(GROQ)])
    test = (await report(admin, url))["test"]
    assert (test["a"]["requests"], test["b"]["requests"], test["skipped"]) == (0, 0, 3)
    assert test["errors"] is None and test["thumbs"] is None
    page = (await admin.get(url)).text
    assert "mostly not asked" in page and "nothing to compare yet" in page


async def test_a_vote_of_another_team_is_not_ours(admin, shop, url, db):  # noqa: F811
    traffic = Traffic(db, shop["id"], await set_test(db, needed=10))
    await traffic.add("a")
    other = await db.fetchval("INSERT INTO teams (name) VALUES ('other') RETURNING id")
    await db.execute("INSERT INTO feedback VALUES ($1, $2, 1)", other, f"{1:032x}")
    assert (await report(admin, url))["test"]["a"]["votes"] == 0


@pytest.mark.parametrize(
    ("bad_a", "bad_b", "sentence"),
    [
        (2, 30, "B is worse: it fails more often."),
        (30, 2, "B is better: it fails less often."),
        (5, 6, "No clear difference."),
    ],
)
async def test_the_verdict_at_the_end(admin, shop, url, db, bad_a, bad_b, sentence):  # noqa: F811
    traffic = Traffic(db, shop["id"], await set_test(db, needed=120))
    await traffic.add("a", 60 - bad_a)
    await traffic.add("a", bad_a, fallback=True)
    await traffic.add("b", 60 - bad_b)
    await traffic.add("b", bad_b, **SAVED)
    assert (await report(admin, url))["test"]["verdict"] == sentence
    assert sentence in (await admin.get(url)).text


# ---------------------------------------------------------------- starting and stopping


async def test_a_test_from_start_to_end(admin, shop, url, pool):  # noqa: F811
    answer = await start(admin, url, share_percent="20", points="10")
    assert (answer.status_code, answer.headers["location"]) == (303, f"{url}?saved=1")
    split = (await caller(pool, shop["api_key"])).routes[ROUTE].ab_split
    assert (split["model"], split["share"]) == (GEMINI, 0.2)
    # Hardly any requests so far, so it plans with 5%:
    # 7.84 * (0.05 * 0.95 / 0.8 + 0.15 * 0.85 / 0.2) / 0.1² = 546.4
    assert (split["needed"], split["error_rate"]) == (547, 0.05)
    page = await admin.get(url)
    assert "about 547 more requests" in page.text and f"{url}/test" not in Forms(page.text).found

    # The route must stay as it is until the test is over.
    route = f"/teams/{shop['id']}/routes/{url.split('/')[-1]}"
    changed = await send(admin, route, route, policy="best")
    assert changed.status_code == 409 and "Stop the test first" in changed.text
    second = {"model": GROQ, "version": (await report(admin, url))["version"]}
    assert (await admin.post(f"/api{url}/test", json=second)).status_code == 409

    assert (await send(admin, url, f"{url}/stop")).status_code == 303
    split = (await caller(pool, shop["api_key"])).routes[ROUTE].ab_split
    assert split["ended_at"] > split["started_at"]
    page = await admin.get(url)
    assert "stopped" in page.text and "Thumbs up" in page.text, "the results stay"
    assert (await send(admin, route, route, policy="best")).status_code == 303
    again = {"version": (await report(admin, url))["version"]}
    assert (await admin.post(f"/api{url}/stop", json=again)).status_code == 409
    assert (await start(admin, url)).status_code == 303


async def test_the_plan_uses_the_error_rate_of_the_last_days(admin, shop, url, db):  # noqa: F811
    traffic = Traffic(db, shop["id"], datetime.now(IST) - timedelta(hours=5))
    await traffic.add(None, 80)
    await traffic.add(None, 20, **BROKEN)
    await start(admin, url, share_percent="50", points="5")
    # 7.84 * (0.2 * 0.8 / 0.5 + 0.25 * 0.75 / 0.5) / 0.05² = 2179.5
    test = (await report(admin, url))["test"]
    assert (test["error_rate"], test["needed"]) == (0.2, 2180)


async def test_requests_after_the_end_do_not_count(admin, shop, url, db):  # noqa: F811
    ended = datetime.now(IST) - timedelta(hours=1)
    began = await set_test(db, needed=10, ended_at=ended.isoformat())
    traffic = Traffic(db, shop["id"], began)
    await traffic.add("a")
    traffic.at = ended
    await traffic.add("a")
    assert (await report(admin, url))["test"]["a"]["requests"] == 1


@pytest.mark.parametrize(
    ("typed", "problem"),
    [
        ({"share_percent": "0"}, "1 or more"),
        ({"share_percent": "60"}, "50 or less"),
        ({"share_percent": "ten"}, "must be a number"),
        ({"share_percent": "nan"}, "normal number"),
        ({"points": "0"}, "1 or more"),
        ({"model": EVIL}, "a model of our catalog"),
    ],
)
async def test_a_mistake_is_shown_and_nothing_is_saved(admin, url, db, typed, problem):  # noqa: F811
    answer = await start(admin, url, **typed)
    assert answer.status_code == 400
    assert problem in answer.text and "Nothing was saved" in answer.text and EVIL not in answer.text
    assert await db.fetchval("SELECT ab_split FROM routes") is None


async def test_a_test_against_itself_makes_no_sense(admin, shop, db):  # noqa: F811
    body = {"name": "one", "models": [GROQ]}
    made = (await admin.post(f"/api/teams/{shop['id']}/routes", json=body)).json()
    answer = await start(admin, f"/experiments/{made['id']}", model=GROQ)
    assert answer.status_code == 400 and "both arms would be equal" in answer.text


async def test_two_admins_do_not_undo_each_other(admin, url, db):  # noqa: F811
    open_page = await admin.get(url)
    assert (await start(admin, url)).status_code == 303
    late = await send(admin, open_page, f"{url}/shadow", candidate=GROQ_2)
    assert late.status_code == 409 and "Somebody else changed this" in late.text
    assert await db.fetchval("SELECT shadow_model FROM routes") is None
    # The page that came back has seen the change, so now it works.
    assert (await send(admin, late, f"{url}/shadow")).status_code == 303
    assert await db.fetchval("SELECT shadow_model FROM routes") == GROQ_2


async def test_names_are_shown_as_text(admin, db, url):  # noqa: F811
    await db.execute("UPDATE teams SET name = $1", EVIL)
    await set_test(db, needed=10, model=EVIL)
    for path in ("/experiments", url):
        page = await admin.get(path)
        assert page.status_code == 200 and EVIL not in page.text and "&lt;script&gt;" in page.text


async def test_the_list_and_strangers(admin, shop, url, db):  # noqa: F811
    page = (await admin.get("/experiments")).text
    assert ROUTE in page and url in page
    await start(admin, url)
    assert GEMINI in (await admin.get("/experiments")).text
    for path in ("/experiments", url, f"/api{url}"):
        assert (await admin.get(path, auth=("admin", "wrong"))).status_code == 401
    evil = {"Origin": "https://evil.example"}
    for form in ("test", "stop", "shadow"):
        assert (await admin.post(f"{url}/{form}", headers=evil)).status_code == 403
    assert (await admin.get("/experiments/999")).status_code == 404


# ---------------------------------------------------------------- shadow traffic


async def add_result(db, team: int, number: int, **fields) -> None:
    row = {"trace_id": str(number), "team_id": team, "route": ROUTE, "candidate_model": GEMINI}
    row |= {"latency_ms": 200.0, "cost_inr": 0.004, "similarity": 0.95, "error_code": None}
    row |= {"live_model": GROQ, "live_latency_ms": 100.0, "live_cost_inr": 0.002}
    row |= fields
    names, places = ", ".join(row), ", ".join(f"${n}" for n in range(1, len(row) + 1))
    await db.execute(f"INSERT INTO shadow_results ({names}) VALUES ({places})", *row.values())


async def test_shadow_traffic_is_switched_on_and_off(admin, shop, url, pool):  # noqa: F811
    await send(admin, url, f"{url}/shadow", candidate=GEMINI, rate_percent="25")
    route = (await caller(pool, shop["api_key"])).routes[ROUTE]
    assert (route.shadow_model, route.shadow_rate) == (GEMINI, 0.25)
    fields = Forms((await admin.get(url)).text).found[f"{url}/shadow"]
    assert (fields["candidate"], fields["rate_percent"]) == ([GEMINI], ["25"])
    # An A/B test does not stand in the way of the shadow, nor the other way round.
    assert (await start(admin, url)).status_code == 303
    assert (await send(admin, url, f"{url}/shadow", candidate="")).status_code == 303
    route = (await caller(pool, shop["api_key"])).routes[ROUTE]
    assert (route.shadow_model, route.shadow_rate) == (None, 0) and route.ab_split
    answer = await send(admin, url, f"{url}/shadow", candidate="no/such")
    assert answer.status_code == 400 and "a model of our catalog" in answer.text


async def test_the_comparison_with_the_candidate(admin, shop, url, db):  # noqa: F811
    team = shop["id"]
    for number, similarity in enumerate([1.0, 0.9, 0.89, None]):
        await add_result(db, team, number, similarity=similarity)
    # A failure has a time and a price as well, but they are not those of an answer.
    bad = {"error_code": "timeout", "similarity": None, "latency_ms": 9000.0, "cost_inr": 0}
    await add_result(db, team, 4, **bad, live_latency_ms=9000.0)
    await add_result(db, team, 5, created_at=datetime.now(IST) - timedelta(days=31))
    await add_result(db, team, 6, route="another")

    [found] = (await report(admin, url))["candidates"]
    counts = [found[name] for name in ("requests", "failed", "compared", "same")]
    assert counts == [5, 1, 3, 2]
    assert found["latency"] == [200, 200] and found["live_latency"] == [100, 100]
    assert (float(found["cost_1000"]), float(found["live_cost_1000"])) == (4, 2)
    page = (await admin.get(url)).text
    assert "67% of 3" in page and "20%" in page and "₹4.00" in page
