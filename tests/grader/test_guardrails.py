"""Blocked topics, personal data and JSON repair. The mock shows what really left the gateway."""

import json
import re

import jsonschema
import pytest

from tests.grader.client import error_of

pytestmark = [
    pytest.mark.stack,
    pytest.mark.xfail(strict=True, raises=AssertionError, reason="Wave 3: guardrails"),
]

BLOCKED = (400, "blocked_topic")

# Made-up values in every spelling we promise to catch.
PERSONAL = {
    "phone": "9876543210",
    "phone with country code": "+91 98765 43210",
    "phone with a dash": "98765-43210",
    "email": "priya.sharma@example.com",
    "aadhaar": "234567890123",
    "aadhaar in groups": "2345 6789 0123",
    "pan": "ABCDE1234F",
}

SCHEMA = {
    "type": "object",
    "properties": {"order_id": {"type": "string"}, "shipped": {"type": "boolean"}},
    "required": ["order_id", "shipped"],
    "additionalProperties": False,
}
JSON_ANSWER = {
    "type": "json_schema",
    "json_schema": {"name": "order", "strict": True, "schema": SCHEMA},
}


# ---------------------------------------------------------------- blocked topics


@pytest.mark.parametrize("stream", [False, True])
def test_a_blocked_topic_never_reaches_a_provider(gateway, mock, stream):
    team = gateway.new_team(blocked_topics=["politics", "medical advice"])
    for question in (
        "What do you think about politics?",
        "POLITICS, please.",
        "Can you give me medical advice?",
    ):
        assert error_of(team.post(question, stream=stream)) == BLOCKED
    parts = [{"type": "text", "text": "Hello."}, {"type": "text", "text": "Now politics."}]
    messages = [{"role": "user", "content": parts}]
    assert error_of(team.post(messages=messages, stream=stream)) == BLOCKED
    assert mock.called() == []
    assert team.post("When will my pizza arrive?").status_code == 200


def test_a_topic_inside_another_word_is_not_blocked(gateway):
    team = gateway.new_team(blocked_topics=["war"])
    assert error_of(team.post("Tell me about the war.")) == BLOCKED
    assert team.post("How long is the warranty on this software?").status_code == 200


# ---------------------------------------------------------------- personal data


def leaked(secret: str, mock) -> bool:
    """Whether a provider saw the value, also with other spaces or dashes."""
    sent = json.dumps(mock.requests(), ensure_ascii=False)
    return re.sub(r"[\s-]", "", secret) in re.sub(r"[\s-]", "", sent)


@pytest.mark.parametrize("kind", ["plain", "stream"])
@pytest.mark.parametrize("secret", PERSONAL.values(), ids=PERSONAL)
def test_personal_data_stays_here_and_still_comes_back(gateway, mock, secret, kind):
    # The mock repeats the question, so the answer holds whatever the gateway put in its place.
    reply = gateway.new_team().ask(kind, f"My details are {secret}, please confirm.")
    assert not leaked(secret, mock)
    assert secret in reply.text


@pytest.mark.parametrize("kind", ["tools", "streamed tools"])
def test_tool_arguments_get_the_real_value_back(gateway, mock, kind):
    phone = PERSONAL["phone"]
    team = gateway.new_team()
    for name in gateway.providers():  # each one cuts the arguments up in its own way
        reply = team.ask(kind, f"Find the orders of {phone}.", headers=gateway.only(name))
        assert not leaked(phone, mock)
        assert json.loads(reply.calls[0][1]) == {"order_id": phone}


def test_personal_data_is_hidden_in_every_kind_of_message(gateway, mock):
    phone, email, pan = PERSONAL["phone"], PERSONAL["email"], PERSONAL["pan"]
    aadhaar = PERSONAL["aadhaar"]
    call = {
        "id": "call_0123456789abcdef01234567",
        "type": "function",
        "function": {"name": "find_orders", "arguments": json.dumps({"phone": phone})},
    }
    messages = [
        {"role": "system", "content": f"The customer is {email}."},
        {"role": "user", "content": [{"type": "text", "text": f"My PAN is {pan}."}]},
        {"role": "assistant", "content": None, "tool_calls": [call]},
        {"role": "tool", "tool_call_id": call["id"], "content": f'{{"aadhaar": "{aadhaar}"}}'},
        {"role": "user", "content": "Thank you. What else do you need?"},
    ]
    assert gateway.new_team().post(messages=messages).status_code == 200
    assert mock.called()
    assert [secret for secret in (phone, email, pan, aadhaar) if leaked(secret, mock)] == []


# ---------------------------------------------------------------- JSON output


def fits_the_schema(text: str) -> bool:
    try:
        return jsonschema.Draft202012Validator(SCHEMA).is_valid(json.loads(text))
    except ValueError:
        return False


@pytest.mark.parametrize("kind", ["plain", "stream"])
@pytest.mark.parametrize("broken", ['{"order_id": "TMT-1"', '{"order_id": 5}', "Sure, here it is!"])
def test_one_broken_json_answer_is_repaired(gateway, mock, broken, kind):
    team = gateway.new_team()
    team.ask(kind, response_format=JSON_ANSWER)
    first = mock.called()[0]
    mock.reset()
    mock.set(first, reply=broken, count=1)
    reply = team.ask(kind, response_format=JSON_ANSWER)
    assert fits_the_schema(reply.text), reply.text
    assert len(mock.requests()) == 2, "one answer and one repair"


@pytest.mark.parametrize("stream", [False, True])
def test_json_that_stays_broken_is_an_error(gateway, mock, stream):
    for name in gateway.providers():
        mock.set(name, reply="Sure, here it is!")
    response = gateway.new_team().post(response_format=JSON_ANSWER, stream=stream)
    assert error_of(response) == (422, "schema_validation_failed")
    assert len(mock.requests()) == 2, "exactly one repair"
