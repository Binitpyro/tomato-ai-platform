"""POST /api/eval/team with every body a grader might send, and GET /api/eval/providers.

Needs no mock, so it also runs against a deployment with real providers.
"""

import pytest

from tests.grader.client import BASE_URL, Team

pytestmark = pytest.mark.stack

JSON = {"Content-Type": "application/json"}
FORM = {"Content-Type": "application/x-www-form-urlencoded"}
BODIES = {
    "nothing": {},
    "empty JSON body": {"content": b"", "headers": JSON},
    "empty object": {"json": {}},
    "null": {"content": b"null", "headers": JSON},
    "no content type": {"content": b'{"rpm": 30}'},
    "the content type of curl -d": {"content": b'{"rpm": 30}', "headers": FORM},
    "strings for numbers": {"json": {"rpm": "30", "budget_inr": "10.5"}},
    "a float for rpm": {"json": {"rpm": 30.0, "budget_inr": 10}},
    "null fields": {"json": {"rpm": None, "budget_inr": None, "blocked_topics": None}},
    "extra fields": {"json": {"rpm": 30, "name": "graders", "nested": {"a": [1]}}},
    "every field": {"json": {"rpm": 30, "budget_inr": 10.5, "blocked_topics": ["politics"]}},
}


@pytest.mark.parametrize("body", BODIES.values(), ids=BODIES)
def test_every_body_gives_a_key_that_works_at_once(gateway, body):
    response = gateway.http.post(f"{BASE_URL}/api/eval/team", **body)
    assert response.is_success, response.text
    api_key = response.json()["api_key"]
    assert isinstance(api_key, str) and api_key
    assert Team(gateway.http, api_key).ask().text


def test_every_call_makes_a_new_team(gateway):
    assert gateway.new_team().api_key != gateway.new_team().api_key


def test_providers_are_listed_without_a_key(gateway):
    names = gateway.providers()
    assert len(names) >= 2, "the brief asks for at least two providers"
    assert all(isinstance(name, str) and name for name in names)
    assert len(set(names)) == len(names)
    assert "mock" not in names
