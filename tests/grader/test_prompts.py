"""Stored prompts and evals on the running stack: from the admin's API to what a provider receives.

The admin's calls need the login of the stack in ADMIN_USER and ADMIN_PASSWORD: "admin" and "mock"
with docker-compose.mock.yml. TEST_DATABASE_URL and TEST_REDIS_URL must point at its stores.
"""

import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx
import pytest
from redis import Redis
from test_traces import fetch

from common.config import Settings
from gateway.auth import hash_key
from tests.grader.client import BASE_URL, Gateway, Mock, Team

pytestmark = pytest.mark.stack

PHONE = "98765 43210"
NO_CACHE = {"Cache-Control": "no-cache"}
# Minutes, when the runner keeps to the free limits, and one minute with FREE_TIER_LIMITS=0.
RUN_LIMIT_S = 900


@pytest.fixture
def admin(http: httpx.Client):
    settings = Settings.from_env()
    login = settings.admin_user, settings.admin_password.get_secret_value()
    if not login[1]:
        pytest.fail("Set ADMIN_USER and ADMIN_PASSWORD to the login of the stack.", pytrace=False)

    def post(path: str, **body: Any) -> dict[str, Any]:
        answer = http.post(f"{BASE_URL}{path}", json=body, auth=login)
        assert answer.is_success, answer.text
        return answer.json()

    return post


def new_prompt(admin, team: Team, *templates: str) -> int:
    """A prompt called "helper" for this team, with one version for each template."""
    sql = "SELECT name FROM teams t JOIN api_keys k ON k.team_id = t.id WHERE key_hash = $1"
    name = fetch(sql, hash_key(team.api_key))[0]["name"]
    prompt_id = admin("/api/prompts", team=name, name="helper", template=templates[0])["id"]
    for template in templates[1:]:
        admin(f"/api/prompts/{prompt_id}/versions", template=template)
    admin(f"/api/prompts/{prompt_id}/promote", version=1)
    return prompt_id


def system_texts(mock: Mock) -> list[str]:
    return [request["body"]["messages"][0]["content"] for request in mock.requests()]


def test_a_promotion_reaches_every_worker_within_a_second(gateway: Gateway, mock: Mock, admin):
    team = gateway.new_team(rpm=1000)
    prompt_id = new_prompt(admin, team, "Text one.", "Text two.")
    url = os.environ.get("TEST_REDIS_URL") or Settings().redis_url
    with Redis.from_url(url) as redis:
        assert redis.pubsub_numsub("config")[0][1] >= 2  # both workers listen

    def ask_everybody() -> set[str]:
        """What the providers get from 24 requests at once, which are enough to meet each worker."""
        mock.reset()
        with ThreadPoolExecutor(24) as pool:
            jobs = [
                pool.submit(team.post, headers=NO_CACHE, prompt={"id": "helper"}) for _ in range(24)
            ]
        assert {job.result().status_code for job in jobs} == {200}
        return set(system_texts(mock))

    assert ask_everybody() == {"Text one."}
    for version, text in ((2, "Text two."), (1, "Text one.")):  # and back
        started = time.monotonic()
        admin(f"/api/prompts/{prompt_id}/promote", version=version)
        time.sleep(max(0, started + 0.5 - time.monotonic()))
        assert time.monotonic() - started < 1
        assert ask_everybody() == {text}


def test_a_variable_cannot_run_code_or_carry_a_phone_number_out(
    gateway: Gateway, mock: Mock, admin
):
    team = gateway.new_team()
    new_prompt(admin, team, "Customer: {{who}}. Note: {{note}}")
    note = "{{who}} {{ 7 * 7 }} {% raw %} <script>alert(1)</script>"
    variables = {"who": f"Asha, {PHONE}", "note": note}
    answer = team.sdk.chat.completions.create(
        model="auto", messages=[], extra_body={"prompt": {"id": "helper", "variables": variables}}
    )
    assert answer.choices[0].message.content
    assert system_texts(mock) == [f"Customer: Asha, [PHONE_1]. Note: {note}"]
    assert PHONE not in json.dumps(mock.requests())


def test_the_header_works_and_the_trace_names_the_version(gateway: Gateway, mock: Mock, admin):
    team = gateway.new_team()
    new_prompt(admin, team, "Be kind.")
    answer = team.post(headers={"X-Tomato-Prompt": "helper"})
    assert answer.status_code == 200
    assert system_texts(mock) == ["Be kind."]
    assert team.post(headers={"X-Tomato-Prompt": "nobody"}).status_code == 404
    assert gateway.new_team().post(prompt={"id": "helper"}).status_code == 404  # not their prompt

    sql = "SELECT prompt_version FROM traces WHERE trace_id = $1"
    for _ in range(50):
        if rows := fetch(sql, answer.headers["x-request-id"]):
            break
        time.sleep(0.1)
    assert rows[0]["prompt_version"] == "helper@1"


def test_a_whole_eval_run(gateway: Gateway, mock: Mock, admin):
    """20 cases, 2 versions, 2 models. 5 of the 20 cases expect "deny, 0" and 4 "escalate, 0"."""
    text = {"reason": "r", "customer_message": "m", "amount_inr": 0}
    mock.set("gemini", reply=json.dumps(text | {"decision": "deny"}))
    mock.set("nvidia", reply=json.dumps(text | {"decision": "escalate"}))
    models = ["gemini/gemini-3.5-flash-lite", "nvidia/nemotron-3.5-lightning"]
    run_id = admin(
        "/api/evals", dataset="refunds", prompt="refund-agent", versions=[1, 2], models=models
    )["id"]

    started = time.monotonic()
    while (run := fetch("SELECT status, error FROM eval_runs WHERE id = $1", run_id)[0])[0] in (
        "queued",
        "running",
    ):
        assert time.monotonic() - started < RUN_LIMIT_S
        time.sleep(1)
    assert tuple(run) == ("done", None)
    sql = """
        SELECT model, version, count(*), round(avg(score)::numeric, 2)::float, min(cost_inr) > 0
        FROM eval_results e JOIN prompt_versions v ON v.id = version_id
        WHERE run_id = $1 GROUP BY 1, 2 ORDER BY 1, 2
    """
    assert [tuple(row) for row in fetch(sql, run_id)] == [
        (models[0], 1, 20, 0.25, True),
        (models[0], 2, 20, 0.25, True),
        (models[1], 1, 20, 0.2, True),
        (models[1], 2, 20, 0.2, True),
    ]
