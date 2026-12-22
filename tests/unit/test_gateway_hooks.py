"""The two hooks for the graders."""

import json
from decimal import Decimal

import httpx
import pytest
from test_gateway_fakes import FakeAdapter, make_app, make_router, model

from gateway.auth import hash_key


@pytest.fixture
def app():
    return make_app(make_router(FakeAdapter("groq")))


async def post(app, body: bytes | str = b"", **headers) -> httpx.Response:
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post("/api/eval/team", content=body, headers=headers)


async def get(app, path: str) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.get(path)


async def team_for(app, body: bytes | str) -> tuple[Decimal, list[str], int]:
    """The budget, topics and rpm that are stored for this body."""
    response = await post(app, body)
    assert response.status_code == 200, response.text
    _name, budget, topics, _hash, _prefix, rpm = app.state.db.inserted[-1]
    return budget, topics, rpm


async def test_the_answer_is_only_the_key_and_only_its_hash_is_stored(app):
    response = await post(app)
    assert response.status_code == 200
    assert list(response.json()) == ["api_key"]
    key = response.json()["api_key"]
    stored = app.state.db.inserted[0]
    assert hash_key(key) in stored
    assert key not in stored
    assert key.startswith(stored[4])  # the prefix people use to tell keys apart


async def test_every_team_is_new(app):
    keys = {(await post(app)).json()["api_key"] for _ in range(3)}
    names = {values[0] for values in app.state.db.inserted}
    assert len(keys) == len(names) == 3


DEFAULTS = (Decimal(50), [], 60)


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"  \n",
        b"null",
        b"{}",
        b'{"rpm": null, "budget_inr": null, "blocked_topics": null}',
        b'{"something": "else", "nested": {"a": 1}}',
    ],
)
async def test_missing_values_use_the_defaults(app, body):
    assert await team_for(app, body) == DEFAULTS


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"rpm": 3}, (Decimal(50), [], 3)),
        ({"rpm": "3"}, (Decimal(50), [], 3)),
        ({"rpm": " 3 "}, (Decimal(50), [], 3)),
        ({"rpm": 3.0}, (Decimal(50), [], 3)),
        ({"rpm": "2.9"}, (Decimal(50), [], 2)),
        ({"budget_inr": 0.1}, (Decimal("0.1"), [], 60)),
        ({"budget_inr": "0.000001"}, (Decimal("0.000001"), [], 60)),
        ({"budget_inr": "1e2"}, (Decimal(100), [], 60)),
        # Zero blocks everything. It must not turn into the default.
        ({"rpm": 0, "budget_inr": 0}, (Decimal(0), [], 0)),
        ({"rpm": "0", "budget_inr": "0"}, (Decimal(0), [], 0)),
        # Too large for the columns.
        ({"rpm": 10**12, "budget_inr": 10**12}, (Decimal("99999999.999999"), [], 2**31 - 1)),
        ({"budget_inr": "1e999999"}, (Decimal("99999999.999999"), [], 60)),
    ],
)
async def test_numbers_in_every_shape(app, fields, expected):
    assert await team_for(app, json.dumps(fields)) == expected


@pytest.mark.parametrize(
    ("topics", "expected"),
    [
        (["politics", "religion"], ["politics", "religion"]),
        ("politics", ["politics"]),
        ([], []),
        ("", []),
        ([" politics ", "", None], ["politics"]),
        ([42], ["42"]),
        (["राजनीति"], ["राजनीति"]),
        (["a\0b", "x\ud800y"], ["ab", "xy"]),  # Postgres cannot store these characters
    ],
)
async def test_topics_as_a_list_or_one_string(app, topics, expected):
    assert (await team_for(app, json.dumps({"blocked_topics": topics})))[1] == expected


async def test_a_public_hook_does_not_store_endless_topics(app):
    topics = (await team_for(app, json.dumps({"blocked_topics": ["x" * 5000] * 5000})))[1]
    assert len(topics) == 100
    assert len(topics[0]) == 200


@pytest.mark.parametrize(
    "body",
    [
        '{"rpm": -1}',
        '{"rpm": "-1"}',
        '{"rpm": "fast"}',
        '{"rpm": ""}',
        '{"rpm": true}',
        '{"rpm": [3]}',
        '{"rpm": NaN}',
        '{"budget_inr": -0.01}',
        '{"budget_inr": Infinity}',
        '{"budget_inr": {"amount": 5}}',
        '{"blocked_topics": {"politics": true}}',
        '{"blocked_topics": [["politics"]]}',
        "[]",
        '"rpm"',
        "{not json",
        "[" * 100_000,
        b"\xff\xfe",
    ],
)
async def test_what_makes_no_sense_is_a_400_and_creates_nothing(app, body):
    response = await post(app, body)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request"
    assert app.state.db.inserted == []


@pytest.mark.parametrize("content_type", ["text/plain", "application/x-www-form-urlencoded", "?"])
async def test_the_content_type_does_not_matter(app, content_type):
    response = await post(app, '{"rpm": 3}', **{"content-type": content_type})
    assert response.status_code == 200
    assert app.state.db.inserted[0][-1] == 3


async def test_providers_are_those_with_a_key_and_a_model():
    """gemini has a key but no model, nvidia a model but no key."""
    adapters = [FakeAdapter("openrouter"), FakeAdapter("groq"), FakeAdapter("gemini")]
    models = [model("groq/a"), model("groq/b"), model("nvidia/a"), model("openrouter/a")]
    app = make_app(make_router(*adapters, models=models))
    response = await get(app, "/api/eval/providers")
    assert response.json() == {"providers": ["groq", "openrouter"]}


async def test_without_the_flag_the_hooks_do_not_exist():
    app = make_app(make_router(FakeAdapter("groq")), hooks=False)
    for response in (await post(app), await get(app, "/api/eval/providers")):
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "not_found"
