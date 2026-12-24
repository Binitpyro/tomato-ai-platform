"""The gateway through the real OpenAI SDK, once per provider.

Every test with a `sdk` argument runs once for each provider: the chaos header fails the
others, and at the end the mock confirms that only the wanted one was asked.
"""

import json
import re
from collections.abc import Iterator

import openai
import pytest

from tests.grader.client import (
    BASE_URL,
    MOCK_URL,
    PROVIDERS,
    Gateway,
    Team,
    chat_body,
    error_of,
    join,
    new_question,
    tool,
)

pytestmark = pytest.mark.stack

ORDER_TOOLS = [tool("get_order_status")]
GATEWAY_CALL_ID = re.compile(r"call_[0-9a-f]{24}")
UNKNOWN_FIELDS = {"made_up": 1, "store": False, "metadata": {"a": "b"}, "service_tier": "auto"}


@pytest.fixture(scope="module")
def shared_team(http) -> Team:
    """One team for the whole file. Chaos requests skip the cache, so sharing it is safe."""
    return Gateway(http).new_team(rpm=1000)


@pytest.fixture(params=PROVIDERS)
def sdk(request, gateway, shared_team) -> Iterator[openai.OpenAI]:
    provider = request.param
    assert provider in gateway.providers()
    yield shared_team.sdk.with_options(default_headers=gateway.only(provider))
    if MOCK_URL:
        assert set(gateway.mock.called()) == {provider}


# ---------------------------------------------------------------- text


def test_plain(sdk):
    answer = sdk.chat.completions.create(**chat_body())
    choice = answer.choices[0]
    assert (answer.object, choice.index, choice.message.role) == ("chat.completion", 0, "assistant")
    assert answer.id and answer.created and answer.model
    assert choice.message.content and choice.finish_reason == "stop"
    assert choice.message.tool_calls is None
    usage = answer.usage
    assert usage.prompt_tokens > 0 and usage.completion_tokens > 0
    assert usage.total_tokens == usage.prompt_tokens + usage.completion_tokens


def test_stream_without_usage(sdk):
    chunks = list(sdk.chat.completions.create(**chat_body(), stream=True))
    # Many clients read chunk.choices[0] without looking, so there must always be one.
    assert all(len(chunk.choices) == 1 for chunk in chunks)
    assert all(chunk.usage is None for chunk in chunks)
    assert {chunk.object for chunk in chunks} == {"chat.completion.chunk"}
    assert len({chunk.id for chunk in chunks}) == 1
    assert chunks[0].choices[0].delta.role == "assistant"
    finishes = [c.choices[0].finish_reason for c in chunks if c.choices[0].finish_reason]
    assert finishes == ["stop"]
    assert join(chunks).text


def test_stream_with_usage(sdk):
    body = chat_body(stream=True, stream_options={"include_usage": True})
    *chunks, last = sdk.chat.completions.create(**body)
    assert last.choices == []
    assert last.usage.total_tokens == last.usage.prompt_tokens + last.usage.completion_tokens > 0
    assert all(chunk.usage is None and chunk.choices for chunk in chunks)


def test_stream_holds_only_openai_fields(sdk):
    chunks = sdk.chat.completions.create(**chat_body(), stream=True)
    fields = {name for c in chunks for name in c.choices[0].delta.model_dump(exclude_unset=True)}
    assert fields <= {"role", "content", "refusal", "tool_calls"}


def test_content_as_a_list_of_parts(sdk):
    parts = [{"type": "text", "text": "Where is my order?"}, {"type": "text", "text": "TMT-104233"}]
    answer = sdk.chat.completions.create(
        model="auto", messages=[{"role": "user", "content": parts}]
    )
    assert answer.choices[0].message.content


def test_a_longer_conversation(sdk):
    messages = [
        {"role": "system", "content": "You are a support agent."},
        {"role": "user", "content": "Hello"},
        {"role": "assistant", "content": "Hi, how can I help?"},
        {"role": "user", "content": "Where is order TMT-104233?"},
    ]
    answer = sdk.chat.completions.create(model="auto", messages=messages)
    assert answer.choices[0].message.content


def test_unknown_parameters_are_accepted(sdk):
    body = chat_body(temperature=0.2, seed=1, user="u", max_tokens=200, stop=None)
    answer = sdk.chat.completions.create(**body, extra_body=UNKNOWN_FIELDS)
    assert answer.choices[0].message.content


# ---------------------------------------------------------------- tools


def test_tool_round_trip(sdk):
    body = chat_body(tools=ORDER_TOOLS)
    choice = sdk.chat.completions.create(**body).choices[0]
    assert choice.finish_reason == "tool_calls"
    [call] = choice.message.tool_calls
    assert GATEWAY_CALL_ID.fullmatch(call.id)
    assert (call.type, call.function.name) == ("function", "get_order_status")
    assert json.loads(call.function.arguments)["order_id"]
    # Back exactly as the SDK gave it, which is what most agents do.
    result = {"role": "tool", "tool_call_id": call.id, "content": '{"status": "shipped"}'}
    body["messages"] += [choice.message, result]
    answer = sdk.chat.completions.create(**body).choices[0]
    assert answer.finish_reason == "stop" and "shipped" in answer.message.content.lower()


def test_streamed_tool_round_trip(sdk):
    body = chat_body(tools=ORDER_TOOLS)
    chunks = list(sdk.chat.completions.create(**body, stream=True))
    finishes = [c.choices[0].finish_reason for c in chunks if c.choices[0].finish_reason]
    assert finishes == ["tool_calls"]
    first, *rest = [call for c in chunks for call in c.choices[0].delta.tool_calls or []]
    assert (first.index, first.type, first.function.name) == (0, "function", "get_order_status")
    assert GATEWAY_CALL_ID.fullmatch(first.id)
    assert all((piece.index, piece.id, piece.function.name) == (0, None, None) for piece in rest)
    [(name, arguments)] = join(chunks).calls
    assert json.loads(arguments)["order_id"]
    # Back as a message written by hand: whatever a provider added to the call is lost.
    call = {
        "id": first.id,
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }
    body["messages"] += [
        {"role": "assistant", "content": None, "tool_calls": [call]},
        {"role": "tool", "tool_call_id": first.id, "content": '{"status": "shipped"}'},
    ]
    reply = join(sdk.chat.completions.create(**body, stream=True))
    assert reply.finish == "stop" and "shipped" in reply.text.lower()


@pytest.mark.usefixtures("mock")  # a real model may prefer one call at a time
def test_two_tool_calls_at_once(sdk):
    body = chat_body(
        "Use get_order_status and get_refund_policy for TMT-104233.",
        tools=[tool("get_order_status"), tool("get_refund_policy")],
    )
    plain = sdk.chat.completions.create(**body).choices[0].message.tool_calls
    assert [call.function.name for call in plain] == ["get_order_status", "get_refund_policy"]
    assert len({call.id for call in plain}) == 2
    calls = join(sdk.chat.completions.create(**body, stream=True)).calls
    assert [name for name, _ in calls] == ["get_order_status", "get_refund_policy"]
    assert all(json.loads(arguments) == {"order_id": "TMT-104233"} for _, arguments in calls)


def test_tool_choice_reaches_the_provider(sdk):
    # The question must not demand the tool as well: real Gemini then sends a broken tool call.
    body = chat_body(new_question(), tools=ORDER_TOOLS, tool_choice="none")
    answer = sdk.chat.completions.create(**body)
    assert answer.choices[0].message.content and not answer.choices[0].message.tool_calls


# ---------------------------------------------------------------- the same for every provider


@pytest.mark.parametrize("model", ["auto", "gpt-4o", "no-such-model"])
def test_unknown_models_are_routed(gateway, shared_team, model):
    assert shared_team.ask(model=model).text


def test_the_raw_stream_is_server_sent_events(gateway, shared_team):
    response = shared_team.post(stream=True)
    assert response.headers["content-type"].startswith("text/event-stream")
    lines = [line for line in response.text.split("\n") if line]
    assert lines[-1] == "data: [DONE]"
    assert all(json.loads(line.removeprefix("data: ")) for line in lines[:-1])


def test_models_are_listed(gateway, shared_team):
    models = list(shared_team.sdk.models.list())
    assert models and all(model.id and model.object == "model" for model in models)


def test_a_listed_model_can_be_asked_for(gateway, shared_team):
    model = next(iter(shared_team.sdk.models.list())).id
    assert shared_team.ask(model=model).text


@pytest.mark.parametrize("key", ["wrong", "sk-" + "0" * 40])
def test_a_wrong_key_is_an_authentication_error(gateway, key):
    with pytest.raises(openai.AuthenticationError) as caught:
        Team(gateway.http, key).ask()
    assert caught.value.code == "invalid_api_key"


def test_no_key_at_all(gateway):
    response = gateway.http.post(f"{BASE_URL}/v1/chat/completions", json=chat_body())
    assert error_of(response) == (401, "invalid_api_key")


@pytest.mark.parametrize("bad", [{"messages": []}, {"messages": "hi"}, {"max_tokens": 0}])
def test_a_wrong_body_is_a_bad_request(gateway, shared_team, bad):
    with pytest.raises(openai.BadRequestError) as caught:
        shared_team.sdk.chat.completions.create(**{**chat_body(), **bad})
    assert caught.value.code == "invalid_request"


def test_too_many_requests_are_a_rate_limit_error(gateway):
    team = gateway.new_team(rpm=1)
    team.ask()
    error = None
    try:
        team.ask()
    except openai.RateLimitError as caught:
        error = caught
    assert error is not None and error.code == "rate_limit_exceeded"
