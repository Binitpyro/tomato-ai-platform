"""Who gets into which arm of an A/B test, and which models an arm asks."""

import json
from dataclasses import replace

import pytest
from starlette.datastructures import Headers
from test_gateway_chat import client_for
from test_gateway_fakes import (
    AUTH,
    HELLO,
    KEY,
    KEY_ROW,
    WORKS,
    FakeAdapter,
    count,
    fail,
    make_app,
    make_router,
    model,
    say,
)

import gateway.main
import gateway.router
from common.providers.base import FailureKind
from common.schemas import ChatRequest
from common.trace import new_trace
from gateway import cache
from gateway.auth import BUILT_IN_ROUTES, Caller, Route, hash_key
from gateway.breaker import Seen
from gateway.experiments import assign_arm
from gateway.router import Call, in_order

B = "nvidia/new"
TEST = {"model": B, "share": 0.1}
MODELS = [model("groq/one"), model("gemini/one"), model(B, last_resort=True)]
ROUTER = make_router(*(FakeAdapter(name) for name in ("groq", "gemini", "nvidia")), models=MODELS)


def call_of(split=TEST, route="refunds", models=(), headers=None, **fields) -> Call:
    routes = BUILT_IN_ROUTES | {route: Route("cheapest", list(models), split)}
    caller = replace(Caller(**KEY_ROW), routes=routes)
    req = ChatRequest(**{"messages": HELLO, "model": route, **fields})
    return Call(req, caller, Headers(headers or {}), new_trace(team_id=3))


def arm(*args, **fields) -> str | None:
    call = call_of(*args, **fields)
    assign_arm(call, ROUTER)
    return call.trace.ab_arm


def people_in_b(**fields) -> set[int]:
    return {n for n in range(2000) if arm(user=f"user-{n}", **fields) == "b"}


def test_the_split_is_as_large_as_asked():
    # 200 are expected. Pure chance stays within 4 standard deviations of 13.4 each.
    assert 146 <= len(people_in_b()) <= 254
    assert 911 <= len(people_in_b(split=TEST | {"share": 0.5})) <= 1089


def test_without_a_person_every_request_is_drawn_anew():
    arms = [arm() for _ in range(2000)]
    assert 146 <= arms.count("b") <= 254 and None not in arms


def test_the_same_person_stays_and_another_test_picks_others():
    people = people_in_b()
    assert people == people_in_b()
    assert people <= people_in_b(split=TEST | {"share": 0.2}), "a larger share keeps its people"
    # About 20 of 200 are in both by chance.
    assert len(people & people_in_b(route="sales")) < 50
    assert len(people & people_in_b(split=TEST | {"model": "groq/one"})) < 50


def test_the_user_counts_before_the_session():
    half = TEST | {"share": 0.5}
    for name in map(str, range(50)):
        by_user = arm(half, user=name)
        assert arm(half, headers={"X-Tomato-Session": name}) == by_user
        assert arm(half, user=name, headers={"X-Tomato-Session": f"other {name}"}) == by_user


ALL_B = TEST | {"share": 1}


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({}, "b"),
        ({"split": None}, None),
        ({"split": {}}, None),
        ({"split": ALL_B | {"ended_at": "2026-12-23T10:00:00+05:30"}}, None),
        ({"headers": {"X-Tomato-Chaos": "fail-provider=groq"}}, None),
        ({"model": "groq/one", "headers": {"X-Tomato-Route": "refunds"}}, None),
        ({"model": "new", "headers": {"X-Tomato-Route": "refunds"}}, None),  # the provider's name
        # Many apps send some name out of habit. It means nothing to us, so they take part.
        ({"model": "gpt-whatever", "headers": {"X-Tomato-Route": "refunds"}}, "b"),
        ({"model": "auto"}, None),  # not on this route
    ],
)
def test_who_takes_part(changes, expected):
    assert arm(**{"split": ALL_B, **changes}) == expected


@pytest.mark.parametrize(
    ("models", "expected"),
    [
        ([], [B, "gemini/one", "groq/one"]),
        (["groq/one"], [B, "groq/one"]),  # B needs no place in the list of the route
    ],
)
def test_b_puts_its_model_first_and_keeps_the_others(models, expected):
    call = call_of(ALL_B, models=models)
    assign_arm(call, ROUTER)
    assert [m.id for m in in_order(call, ROUTER.able(call), Seen())] == expected


def test_a_is_the_route_as_it_is():
    call = call_of(TEST | {"share": 0}, models=["groq/one"])
    before = call.route
    assign_arm(call, ROUTER)
    assert call.trace.ab_arm == "a" and call.route is before


def test_the_cache_keeps_the_arms_apart():
    keys = []
    for share in (0, 1):
        words = [{"role": "user", "content": "How do I cancel my order?"}]
        call = call_of(TEST | {"share": share}, messages=words)
        assign_arm(call, ROUTER)
        question = cache.question_of(call)
        keys.append((question.exact_hash, question.context_hash))
    assert keys[0][0] != keys[1][0] and keys[0][1] != keys[1][1]


# ---------------------------------------------------------------- whole requests


@pytest.fixture
def traces(monkeypatch) -> list:
    events: list = []
    monkeypatch.setattr(gateway.main, "emit", events.append)
    monkeypatch.setattr(gateway.router, "RETRY_WAIT_S", (0, 0))
    return events


async def ask(*adapters: FakeAdapter, split=ALL_B, **fields):
    app = make_app(make_router(*adapters, models=[model("groq/one"), model(B)]))
    routes = {"refunds": ["cheapest", [], split, None, 0]}
    app.state.keys._db.keys = {hash_key(KEY): KEY_ROW | {"routes": routes}}
    body = json.dumps({"messages": HELLO, "model": "refunds", **fields})
    async with client_for(app) as client:
        return await client.post("/v1/chat/completions", content=body, headers=AUTH)


@pytest.mark.parametrize("stream", [False, True])
async def test_when_b_fails_the_customer_still_gets_an_answer(traces, stream):
    bad = FakeAdapter("nvidia", fail(FailureKind.UNAVAILABLE))
    response = await ask(bad, FakeAdapter("groq", *WORKS), stream=stream)
    assert response.status_code == 200 and "error" not in response.text
    [trace] = traces
    # This is what the report counts as a failure of B.
    assert (trace.ab_arm, trace.fallback, trace.status) == ("b", True, "ok")
    assert [attempt.model for attempt in trace.attempts] == [B, "groq/one"]


async def test_a_repair_stays_in_its_arm(traces):
    class Learns(FakeAdapter):
        async def stream(self, req):
            self.steps = [say('{"a": 1}' if self.requests else "no json", "stop"), count(9, 9)]
            async for chunk in super().stream(req):
                yield chunk

    groq, nvidia = FakeAdapter("groq", *WORKS), Learns("nvidia")
    response = await ask(groq, nvidia, response_format={"type": "json_object"})
    assert response.json()["choices"][0]["message"]["content"] == '{"a": 1}'
    assert len(nvidia.requests) == 2 and not groq.requests
    assert traces[0].ab_arm == "b" and not traces[0].fallback
