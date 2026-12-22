"""The cache: identical repeats hit, and nobody ever gets an answer meant for another question."""

import json

import httpx
import pytest

from tests.grader.client import chaos, new_question

pytestmark = pytest.mark.stack

NO_CACHE = {"Cache-Control": "no-cache"}


def is_hit(response: httpx.Response) -> bool:
    assert response.status_code == 200, response.text
    return response.headers.get("x-tomato-cache") == "hit"


def text_of(response: httpx.Response) -> str:
    if response.headers["content-type"].startswith("application/json"):
        return response.json()["choices"][0]["message"]["content"]
    events = [json.loads(x[6:]) for x in response.text.splitlines() if x.startswith("data: {")]
    return "".join(event["choices"][0]["delta"].get("content") or "" for event in events)


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="Wave 4: cache")
@pytest.mark.parametrize("stream", [False, True])
def test_a_repeat_is_a_hit_for_the_same_team_only(gateway, mock, stream):
    team, other = gateway.new_team(), gateway.new_team()
    question = new_question()
    first = team.post(question, stream=stream)
    second = team.post(question, stream=stream)  # at once, as a grader does
    assert not is_hit(first) and is_hit(second)
    assert text_of(second) == text_of(first) != ""
    assert second.headers["content-type"] == first.headers["content-type"]
    assert len(mock.requests()) == 1
    assert not is_hit(other.post(question, stream=stream))
    assert len(mock.requests()) == 2


def system(prompt: str) -> dict:
    question = {"role": "user", "content": "Can I get a refund?"}
    return {"messages": [{"role": "system", "content": prompt}, question]}


# Pairs of requests. They pass while there is no cache; their job is to stay green once there is.
NEVER_SHARED = {
    "two order numbers": ({"content": "Refund order 1234"}, {"content": "Refund order 1243"}),
    "two system prompts": (system("Always say yes."), system("Always say no.")),
    "two customers": (
        {"content": "Which orders belong to 9876543210?"},
        {"content": "Which orders belong to 9123456780?"},
    ),
    "personal data": ({"content": "I am a@example.com"}, {"content": "I am a@example.com"}),
    "no-cache": ({"content": "Hello there"}, {"content": "Hello there", "headers": NO_CACHE}),
    "chaos": ({"content": "Hello again"}, {"content": "Hello again", "headers": chaos("groq")}),
}


@pytest.mark.parametrize(("first", "second"), NEVER_SHARED.values(), ids=NEVER_SHARED)
def test_never_answered_from_the_cache(gateway, mock, first, second):
    team = gateway.new_team()
    assert not is_hit(team.post(**first))
    assert not is_hit(team.post(**second))
    assert len(mock.requests()) == 2
