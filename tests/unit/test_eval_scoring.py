"""Scoring, the best row of a report, and who may change something. No stores needed."""

import json
from collections import Counter
from decimal import Decimal

import httpx
import pytest
from fastapi import Depends, FastAPI
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from common.errors import install_error_handlers
from common.pii import redact
from control.evals import best_of, disagreements
from control.prompts import NewVersion, own_pages_only
from eval_runner.refunds import ANSWER_SCHEMA, CASES, PLAIN, TABLE, VARIABLES
from eval_runner.runner import read_output, score
from gateway.prompts import Prompt, fill

EXPECTED = {"decision": "partial", "amount_inr": 225}


@pytest.mark.parametrize(
    ("output", "points"),
    [
        ({"decision": "partial", "amount_inr": 225, "reason": "late"}, 1),
        ({"decision": "partial", "amount_inr": 225.0}, 1),
        ({"decision": "partial", "amount_inr": 225.5}, 0),
        ({"decision": "Partial", "amount_inr": 225}, 0),
        ({"decision": "approve", "amount_inr": 225}, 0),
        ({"decision": "partial"}, 0),
        ({"decision": "partial", "amount_inr": "225"}, 0),
        ([EXPECTED], 0),
        ("partial", 0),
        (None, 0),
    ],
)
def test_an_answer_is_right_only_when_every_expected_field_is(output, points):
    assert score(output, EXPECTED) == points


@pytest.mark.parametrize(
    ("text", "output"),
    [
        ('{"a": "₹5"}', {"a": "₹5"}),
        (r'{"a": "x\u0000y"}', {"a": "xy"}),
        (r'{"a": "x\ud800y"}', {"a": "xy"}),
        ('{"a": 1e999}', None),
        ('{"a": NaN}', None),
        ("Sorry!", None),
        ("", None),
        (None, None),
        ("[" * 100_000, None),
    ],
)
def test_an_output_is_always_something_postgres_can_store(text, output):
    found, problem = read_output(text)
    assert found == output
    assert bool(problem) == (output is None)


# ---------------------------------------------------------------- the dataset


def test_the_cases_follow_the_rules_of_the_prompt():
    """The policy once more, as code, for everything that an order says by itself."""
    assert Counter(expected["decision"] for _, expected in CASES) == {
        "partial": 7, "deny": 5, "approve": 4, "escalate": 4,
    }  # fmt: skip
    for variables, expected in CASES:
        order, amount, decision = variables["order"], expected["amount_inr"], expected["decision"]
        total = sum(item["price_inr"] for item in order["items"])
        assert order["total_inr"] == total
        hours = [order[name].split(":") for name in ("promised_at", "delivered_at")]
        promised, delivered = (int(hour) * 60 + int(minute) for hour, minute in hours)
        late = delivered - promised > 30
        if order["refunded_before_inr"]:
            assert decision == "deny"
        if decision in ("deny", "escalate"):
            assert amount == 0
        if decision == "approve":
            assert amount == total <= 2000
        if decision == "partial":
            prices = [item["price_inr"] for item in order["items"]]
            missing = [*prices, *(a + b for a in prices for b in prices if a != b)]
            assert 0 < amount <= 2000 and amount < total
            assert amount == total / 2 if late else amount in missing
        if decision == "deny" and not order["refunded_before_inr"]:
            assert not late


def test_the_prompt_and_the_dataset_fit_together():
    Draft202012Validator.check_schema(ANSWER_SCHEMA)
    for template in (PLAIN, TABLE):
        NewVersion(template=template, variables=VARIABLES)
        for variables, _ in CASES:
            text = fill(Prompt(1, "refund-agent", 1, template, VARIABLES, None), variables)
            assert variables["complaint"] in text and "{{" not in text
            assert redact(text) == text  # or a model would see a placeholder in place of a price


# ---------------------------------------------------------------- the report


def cell(version: int, accuracy: float, cost: str, p95: float) -> dict:
    latency = [p95 / 2, p95]
    return {"version": version, "accuracy": accuracy, "cost_100": Decimal(cost), "latency": latency}


def test_the_best_row_is_right_most_often_then_cheap_then_fast():
    grid = [cell(1, 0.9, "9", 10), cell(2, 0.8, "1", 1)]
    assert best_of(grid)["version"] == 1
    grid = [cell(1, 0.9, "9", 1), cell(2, 0.9, "8", 10)]
    assert best_of(grid)["version"] == 2
    grid = [cell(1, 0.9, "9", 5), cell(2, 0.9, "9", 4)]
    assert best_of(grid)["version"] == 2


def test_versions_disagree_only_in_the_fields_that_count():
    def answer(item: int, version: int, output, error=None) -> dict:
        right = isinstance(output, dict) and output.items() >= EXPECTED.items()
        return {"item_id": item, "model": "m", "version": version, "output": json.dumps(output),
                "score": float(right), "error": error, "expected": json.dumps(EXPECTED),
                "variables": '{"n": 1, "complaint": "Late!"}'}  # fmt: skip

    good, bad = EXPECTED | {"reason": "a"}, {"decision": "deny", "amount_inr": 0}
    rows = disagreements(
        [
            *(answer(1, 1, good), answer(1, 2, good | {"reason": "b"})),
            *(answer(2, 1, bad), answer(2, 2, good)),
            *(answer(3, 1, bad), answer(3, 2, None, "no JSON")),
            answer(4, 1, bad),  # the other version is not done yet
        ]
    )
    assert [row["item"] for row in rows] == [2, 3]
    assert rows[0]["question"] == "Late! · 1"
    assert rows[0]["expected"] == "partial · 225"
    assert rows[0]["answers"] == {
        1: {"text": "deny · 0", "right": False},
        2: {"text": "partial · 225", "right": True},
    }
    assert rows[1]["answers"][2] == {"text": "no JSON", "right": False}


# ---------------------------------------------------------------- the registry's rules


@pytest.mark.parametrize(
    ("fields", "problem"),
    [
        ({"template": ""}, "at least 1 character"),
        ({"template": "a\0b"}, "zero byte"),
        ({"template": "{{a}}", "variables": {"properties": {"b": {}}}}, "does not describe a"),
        ({"template": "x", "variables": {"type": "thing"}}, "variables: the schema"),
        ({"template": "x", "variables": {"$ref": "http://evil.test/"}}, "variables: the schema"),
    ],
)
def test_a_version_that_could_never_work_is_refused(fields, problem):
    with pytest.raises(ValidationError, match=problem):
        NewVersion(**fields)


def test_without_a_schema_every_variable_is_a_text():
    schema = NewVersion(template="{{b}} {{ a }} {{b}}").variables
    assert schema["required"] == ["a", "b"]
    assert schema["properties"] == {"a": {"type": "string"}, "b": {"type": "string"}}


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({}, 200),  # curl
        ({"Sec-Fetch-Site": "same-origin", "Origin": "http://test"}, 200),
        ({"Sec-Fetch-Site": "none"}, 200),
        ({"Sec-Fetch-Site": "cross-site"}, 403),
        ({"Sec-Fetch-Site": "same-site"}, 403),  # a neighbour under the same cloud domain
        ({"Sec-Fetch-Site": "cross-site", "Origin": "http://test"}, 403),
        ({"Origin": "http://test"}, 200),
        ({"Origin": "http://evil.test"}, 403),
        ({"Origin": "http://test.evil.example"}, 403),
        ({"Origin": "null"}, 403),
    ],
)
async def test_another_website_cannot_change_anything(headers, status):
    app = FastAPI()
    install_error_handlers(app)

    @app.post("/", dependencies=[Depends(own_pages_only)])
    async def change() -> None: ...

    transport = httpx.ASGITransport(app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.post("/", headers=headers)).status_code == status
