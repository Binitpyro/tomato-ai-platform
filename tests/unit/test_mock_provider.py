"""The mock providers, on a real socket: dropped connections and pacing need one."""

import asyncio
import json
import threading
import time
from collections.abc import Iterator

import httpx
import jsonschema
import openai
import pytest
import uvicorn

from gateway.providers.mock import SIGNATURE, SIGNATURE_PLACEHOLDER, app

PROVIDERS = ["groq", "gemini", "nvidia", "openrouter"]
ASK = {"model": "m", "messages": [{"role": "user", "content": "Where is order TMT-104233?"}]}
STREAM = {"stream": True, "stream_options": {"include_usage": True}}
SCHEMA = {
    "type": "object",
    "properties": {
        "order_id": {"type": "string"},
        "decision": {"enum": ["approve", "deny"]},
        "amount": {"type": "number", "minimum": 5},
        "items": {"type": "array", "items": {"type": "string"}},
        "note": {"anyOf": [{"type": "string"}, {"type": "null"}]},
        "done": {"type": ["boolean", "null"]},
    },
    "required": ["order_id", "decision", "amount", "items", "note", "done"],
    "additionalProperties": False,
}


def tool(name: str) -> dict:
    parameters = {"type": "object", "properties": {"order_id": {"type": "string"}}}
    return {"type": "function", "function": {"name": name, "parameters": parameters}}


@pytest.fixture(scope="module")
def client() -> Iterator[httpx.Client]:
    """One HTTP client for all tests: creating one loads every certificate and takes a second."""
    mock = uvicorn.Server(uvicorn.Config(app, port=0, log_level="critical"))
    thread = threading.Thread(target=mock.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not mock.started:
        assert time.monotonic() < deadline, "the mock did not start"
        time.sleep(0.01)
    port = mock.servers[0].sockets[0].getsockname()[1]
    with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=10) as client:
        yield client
    mock.should_exit = True
    thread.join(5)


@pytest.fixture
def http(client: httpx.Client) -> Iterator[httpx.Client]:
    client.delete("/_mock")
    yield client
    client.delete("/_mock")


@pytest.fixture(params=PROVIDERS)
def provider(request: pytest.FixtureRequest) -> str:
    return request.param


def post(http: httpx.Client, provider: str, **fields: object) -> httpx.Response:
    return http.post(f"/{provider}/v1/chat/completions", json={**ASK, **fields})


def chunks(http: httpx.Client, provider: str, **fields: object) -> list[dict]:
    lines = post(http, provider, **STREAM, **fields).text.splitlines()
    data = [line.removeprefix("data: ") for line in lines if line.startswith("data: ")]
    assert data[-1] == "[DONE]"
    return [json.loads(item) for item in data[:-1]]


# ---------------------------------------------------------------- through the OpenAI SDK


@pytest.fixture
def sdk(http: httpx.Client, provider: str) -> openai.OpenAI:
    base_url = str(http.base_url.join(f"/{provider}/v1"))
    return openai.OpenAI(api_key="mock", base_url=base_url, max_retries=0, http_client=http)


def test_the_sdk_reads_a_plain_answer(sdk):
    answer = sdk.chat.completions.create(**ASK)
    assert answer.choices[0].message.content == "Mock answer to: Where is order TMT-104233?"
    assert answer.choices[0].finish_reason == "stop"
    assert answer.usage.total_tokens == answer.usage.prompt_tokens + answer.usage.completion_tokens


def test_the_sdk_reads_the_same_answer_from_a_stream(sdk):
    whole = sdk.chat.completions.create(**ASK).choices[0].message.content
    parts = list(sdk.chat.completions.create(**ASK, **STREAM))
    assert "".join(p.choices[0].delta.content or "" for p in parts if p.choices) == whole
    assert parts[-1].usage.completion_tokens > 1


def test_the_sdk_can_finish_a_tool_conversation(sdk):
    tools = [tool("get_order")]
    message = sdk.chat.completions.create(**ASK, tools=tools).choices[0].message
    assert json.loads(message.tool_calls[0].function.arguments) == {"order_id": "TMT-104233"}
    result = {"role": "tool", "tool_call_id": message.tool_calls[0].id, "content": "shipped"}
    messages = [*ASK["messages"], message, result]
    answer = sdk.chat.completions.create(model="m", messages=messages, tools=tools)
    assert answer.choices[0].message.content == "Mock answer to: shipped"


def test_the_sdk_lists_models(sdk):
    assert len(list(sdk.models.list())) == 2


# ---------------------------------------------------------------- the oddities


def test_groq_sends_usage_more_than_once_and_reasoning_apart(http):
    parts = chunks(http, "groq")
    assert parts[-1]["choices"] == []
    assert parts[-1]["usage"] == parts[-2]["x_groq"]["usage"]
    assert parts[1]["choices"][0]["delta"].keys() == {"reasoning", "channel"}


def test_gemini_repeats_a_growing_usage_and_has_no_index(http):
    counts = [part["usage"]["completion_tokens"] for part in chunks(http, "gemini")]
    assert counts == sorted(counts) and counts[0] < counts[-1]
    first, last = chunks(http, "gemini", tools=[tool("get_order")])
    assert "index" not in first["choices"][0]["delta"]["tool_calls"][0]
    assert last["choices"][0]["finish_reason"] == "stop"


def test_nvidia_splits_arguments_and_sends_usage_next_to_content(http):
    last = chunks(http, "nvidia")[-1]
    assert last["choices"][0]["delta"]["content"] and last["usage"]
    parts = chunks(http, "nvidia", tools=[tool("get_order")])
    calls = [c for p in parts for c in p["choices"][0]["delta"].get("tool_calls", [])]
    assert len(calls) > 3
    joined = "".join(call["function"]["arguments"] for call in calls)
    assert json.loads(joined) == {"order_id": "TMT-104233"}


def test_openrouter_sends_a_comment_and_ends_with_a_choice_next_to_usage(http):
    assert post(http, "openrouter", **STREAM).text.startswith(": OPENROUTER PROCESSING\n\n")
    last = chunks(http, "openrouter")[-1]
    assert last["usage"] and last["choices"][0]["finish_reason"] == "stop"


@pytest.mark.parametrize(
    ("extra", "status"),
    [
        ({}, 400),
        ({"extra_content": {"google": {"thought_signature": "changed"}}}, 400),
        ({"extra_content": {"google": {"thought_signature": SIGNATURE}}}, 200),
        ({"extra_content": {"google": {"thought_signature": SIGNATURE_PLACEHOLDER}}}, 200),
    ],
)
def test_gemini_wants_its_signature_back(http, extra, status):
    call = {"id": "call_1", "type": "function", "function": {"name": "f", "arguments": "{}"}}
    messages = [
        *ASK["messages"],
        {"role": "assistant", "tool_calls": [call | extra]},
        {"role": "tool", "tool_call_id": "call_1", "content": "shipped"},
    ]
    assert post(http, "gemini", messages=messages).status_code == status
    assert post(http, "groq", messages=messages).status_code == 200


def test_usage_is_streamed_only_on_request(http, provider):
    assert '"usage"' not in post(http, provider, stream=True).text


def test_every_tool_named_in_the_question_is_called(http, provider):
    messages = [{"role": "user", "content": "Use get_order and get_policy for TMT-1."}]
    tools = [tool("get_order"), tool("other"), tool("get_policy")]
    message = post(http, provider, messages=messages, tools=tools).json()["choices"][0]["message"]
    assert [c["function"]["name"] for c in message["tool_calls"]] == ["get_order", "get_policy"]
    assert len({c["id"] for c in message["tool_calls"]}) == 2


def test_tool_choice_none_gives_text(http, provider):
    answer = post(http, provider, tools=[tool("f")], tool_choice="none").json()
    assert answer["choices"][0]["message"]["content"]


# ---------------------------------------------------------------- how tests steer it


def test_a_schema_gets_a_matching_answer(http, provider):
    wanted = {"type": "json_schema", "json_schema": {"name": "x", "schema": SCHEMA}}
    answer = post(http, provider, response_format=wanted).json()
    jsonschema.validate(json.loads(answer["choices"][0]["message"]["content"]), SCHEMA)


def test_answers_are_deterministic(http, provider):
    first, second = (post(http, provider, tools=[tool("f")]).json() for _ in range(2))
    assert first | {"created": 0} == second | {"created": 0}


def test_the_output_limit_is_obeyed(http, provider):
    http.put(f"/_mock/{provider}", json={"tokens": 50})
    body = post(http, provider, max_tokens=20).json()
    assert body["choices"][0]["finish_reason"] == "length"
    assert body["usage"]["completion_tokens"] == 20


@pytest.mark.parametrize("fault", ["401", "429", "500", 429])
def test_error_faults(http, provider, fault):
    http.put(f"/_mock/{provider}", json={"fault": fault, "retry_after": 7})
    response = post(http, provider, stream=True)
    assert response.status_code == int(fault)
    assert response.headers["retry-after"] == "7"


def test_a_fault_lasts_for_count_requests_and_hits_one_provider(http):
    http.put("/_mock/groq", json={"fault": "500", "count": 2})
    assert [post(http, "groq").status_code for _ in range(3)] == [500, 500, 200]
    assert post(http, "nvidia").status_code == 200


def test_one_broken_reply_and_then_a_good_one(http):
    http.put("/_mock/groq", json={"reply": '{"broken', "count": 1})
    replies = [post(http, "groq").json()["choices"][0]["message"]["content"] for _ in range(2)]
    assert replies[0] == '{"broken' != replies[1]


def test_reset_clears_faults_and_requests(http):
    http.put("/_mock/groq", json={"fault": "500"})
    post(http, "groq")
    http.delete("/_mock")
    assert http.get("/_mock/requests").json() == []
    assert post(http, "groq").status_code == 200


def test_requests_are_recorded_as_they_came(http):
    post(http, "groq", made_up=1)
    post(http, "gemini")
    assert http.get("/_mock/requests").json() == [
        {"provider": "groq", "body": {**ASK, "made_up": 1}},
        {"provider": "gemini", "body": ASK},
    ]


def test_a_timeout_never_answers(http, provider):
    http.put(f"/_mock/{provider}", json={"fault": "timeout"})
    with pytest.raises(httpx.ReadTimeout):
        http.post(f"/{provider}/v1/chat/completions", json=ASK, timeout=0.3)


def test_a_slow_first_byte_delays_the_headers(http):
    http.put("/_mock/groq", json={"fault": "slow_first_byte", "delay_s": 0.3})
    start = time.monotonic()
    with http.stream("POST", "/groq/v1/chat/completions", json={**ASK, **STREAM}) as response:
        assert response.status_code == 200
        assert time.monotonic() - start >= 0.29


@pytest.mark.parametrize("body", [{"fault": "slow_first_byte"}, {"falt": "429"}, {"count": 0}])
def test_a_useless_setting_is_refused(http, body):
    assert http.put("/_mock/groq", json=body).status_code == 422


def test_a_cut_connection_breaks_the_answer(http, provider):
    http.put(f"/_mock/{provider}", json={"fault": "cut_stream"})
    with pytest.raises(httpx.RemoteProtocolError):
        post(http, provider)
    received = b""
    with (
        pytest.raises(httpx.RemoteProtocolError),
        http.stream("POST", f"/{provider}/v1/chat/completions", json={**ASK, **STREAM}) as body,
    ):
        for data in body.iter_raw():
            received += data
    assert b"data: " in received and b"[DONE]" not in received


def test_no_usage_leaves_it_out_everywhere(http, provider):
    http.put(f"/_mock/{provider}", json={"fault": "no_usage"})
    assert "usage" not in post(http, provider).json()
    assert '"usage"' not in post(http, provider, **STREAM).text


async def test_fifty_streams_run_side_by_side(http):
    """What the load test needs: 200 tokens over 2 seconds, however many streams are open."""
    http.put("/_mock/groq", json={"tokens": 200, "seconds": 2})

    async def one(client: httpx.AsyncClient) -> tuple[int, float]:
        start = time.monotonic()
        response = await client.post("/groq/v1/chat/completions", json={**ASK, **STREAM})
        return response.text.count("word"), time.monotonic() - start

    async with httpx.AsyncClient(base_url=http.base_url, timeout=30) as client:
        results = await asyncio.gather(*(one(client) for _ in range(50)))
    assert {words for words, _ in results} == {200}
    # One after the other would take 100 s. No tighter limit: this process also runs the client,
    # and a busy laptop would fail the test for no reason.
    assert all(1.8 < seconds < 20 for _, seconds in results), results
