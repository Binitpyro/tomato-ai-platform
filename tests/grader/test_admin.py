"""The admin's changes on the running stack: each one counts on all gateway workers within a second.

Needs the login of the stack in ADMIN_USER and ADMIN_PASSWORD: "admin" and "mock" with
docker-compose.mock.yml.
"""

import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from uuid import uuid4

import httpx
import pytest

from common.config import Settings
from tests.grader.client import BASE_URL, Gateway, Mock, Team, error_of

pytestmark = pytest.mark.stack

AT_ONCE = 24  # enough requests to meet each worker
NO_CACHE = {"Cache-Control": "no-cache"}


@pytest.fixture
def login() -> tuple[str, str]:
    settings = Settings.from_env()
    password = settings.admin_password.get_secret_value()
    if not password:
        pytest.fail("Set ADMIN_USER and ADMIN_PASSWORD to the login of the stack.", pytrace=False)
    return settings.admin_user, password


class Admin:
    """One team, seen from the admin's side."""

    def __init__(self, http: httpx.Client, login: tuple[str, str]) -> None:
        self.http, self.login = http, login
        made = self.call("POST", "/api/teams", name=f"grader {uuid4().hex}", rpm=1000)
        self.url, self.team = f"/api/teams/{made['id']}", Team(http, made["api_key"])

    def call(self, method: str, path: str, **body: Any) -> dict[str, Any]:
        answer = self.http.request(method, BASE_URL + path, json=body, auth=self.login)
        assert answer.is_success, answer.text
        return answer.json()

    def details(self) -> dict[str, Any]:
        return self.http.get(BASE_URL + self.url, auth=self.login).raise_for_status().json()

    def change(self, **settings: Any) -> None:
        self.call("PATCH", self.url, version=self.details()["version"], **settings)

    def set_rpm(self, rpm: int) -> None:
        [key] = self.details()["keys"]
        self.call("PATCH", f"{self.url}/keys/{key['id']}", version=key["version"], rpm=rpm)

    def answers_soon(self, question: str = "Hello") -> set[tuple[int, str | None]]:
        """What all workers say a moment after a change, and still within one second of it."""
        time.sleep(0.5)

        def ask(number: int) -> tuple[int, str | None]:
            return error_of(self.team.post(f"{question} {number}", headers=NO_CACHE))

        with ThreadPoolExecutor(AT_ONCE) as pool:
            return set(pool.map(ask, range(AT_ONCE)))


def test_every_change_counts_on_all_workers_within_a_second(gateway: Gateway, http, login):
    admin = Admin(http, login)
    fine = {(200, None)}
    assert admin.answers_soon() == fine

    admin.set_rpm(1)
    assert admin.answers_soon() == {(429, "rate_limit_exceeded")}
    admin.set_rpm(1000)
    assert admin.answers_soon() == fine

    admin.change(budget_inr_month=0)
    assert admin.answers_soon() == {(429, "budget_exceeded")}
    admin.change(budget_inr_month=None, budget_tokens_month=1)
    assert admin.answers_soon() == {(429, "budget_exceeded")}
    admin.change(budget_tokens_month=None)
    assert admin.answers_soon() == fine

    admin.change(blocked_topics=["cricket"])
    assert admin.answers_soon("Who won the cricket match?") == {(400, "blocked_topic")}
    admin.change(blocked_topics=[])
    assert admin.answers_soon("Who won the cricket match?") == fine

    [key] = admin.details()["keys"]
    admin.call("POST", f"{admin.url}/keys/{key['id']}/revoke")
    assert admin.answers_soon() == {(401, "invalid_api_key")}
    # A new key of the same team works at once.
    admin.team = Team(http, admin.call("POST", f"{admin.url}/keys", rpm=1000)["api_key"])
    assert admin.answers_soon() == fine


def test_a_route_and_a_policy_decide_who_is_asked(gateway: Gateway, mock: Mock, http, login):
    admin = Admin(http, login)
    models = ["nvidia/nemotron-3.5-lightning"]
    made = admin.call("POST", f"{admin.url}/routes", name="pinned", models=models)
    assert "Only nvidia" in made["warning"]
    time.sleep(0.5)
    assert admin.team.post(model="pinned").status_code == 200
    assert mock.called() == ["nvidia"]

    asked = Counter()
    for policy in ("cheapest", "best"):
        admin.change(routing_policy=policy)
        time.sleep(0.5)
        mock.reset()
        admin.team.post(headers=NO_CACHE)
        asked[mock.requests()[0]["body"]["model"]] += 1
    assert len(asked) == 2  # the cheapest model is not the best one


def test_the_use_of_a_team_is_on_its_page(gateway: Gateway, http, login):
    admin = Admin(http, login)
    admin.change(budget_inr_month=1000)
    assert admin.answers_soon() == {(200, None)}
    for _ in range(50):  # the traces arrive a moment later
        team = admin.details()
        if team["requests_today"] == AT_ONCE:
            break
        time.sleep(0.2)
    assert team["requests_today"] == AT_ONCE
    # Money is a text in JSON, because a float would round it.
    assert float(team["spent_inr_month"]) > 0 and team["spent_tokens_month"] > 0


def test_a_team_and_its_key_from_the_page_and_nothing_for_strangers(gateway: Gateway, http, login):
    fields = {"name": f"page {uuid4().hex}", "rpm": "5", "budget_inr_month": "10"}
    url = f"{BASE_URL}/teams"
    ours = {"Origin": BASE_URL}
    assert http.post(url, data=fields, headers=ours).status_code == 401
    assert http.post(url, data=fields, headers=ours, auth=("admin", "x")).status_code == 401
    evil = {"Origin": "https://evil.example"}
    assert http.post(url, data=fields, headers=evil, auth=login).status_code == 403

    page = http.post(url, data=fields, headers=ours, auth=login)
    assert (page.status_code, page.headers["cache-control"]) == (200, "no-store")
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    [key] = set(re.findall(r"tomato-[0-9a-f]{48}", page.text))
    answers = [error_of(Team(http, key).post()) for _ in range(6)]
    assert answers == [(200, None)] * 5 + [(429, "rate_limit_exceeded")]
