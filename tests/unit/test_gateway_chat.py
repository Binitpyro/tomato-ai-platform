"""The API as callers see it: with the real OpenAI SDK, and byte by byte."""

import asyncio
import json

import httpx
import openai
import pytest
import respx
from test_gateway_fakes import (
    AUTH,
    EMPTY,
    HELLO,
    KEY,
    TOOL,
    WORKS,
    FakeAdapter,
    call_tool,
    count,
    fail,
    make_app,
    make_router,
    model,
    redis_away,
    say,
)

import gateway.main
from common.config import Settings
from common.providers.base import FailureKind
from common.schemas import SSE_DONE
from gateway.providers import create_adapters
from gateway.router import Router

UPSTREAM = "https://gemini.test/v1/chat/completions"


@pytest.fixture
def traces(monkeypatch) -> list:
    """Every trace event that the gateway emits during the test."""
    events: list = []
    monkeypatch.setattr(gateway.main, "emit", events.append)
    return events


def client_for(app) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    return httpx.AsyncClient(transport=transport, base_url="http://test")


async def chat(*adapters: FakeAdapter, headers=AUTH, content=None, **fields) -> httpx.Response:
    """One request to a gateway with these providers."""
    body = content if content is not None else json.dumps({"messages": HELLO, **fields})
    async with client_for(make_app(make_router(*adapters))) as client:
        return await client.post("/v1/chat/completions", content=body, headers=headers)


def events_of(response: httpx.Response) -> list[str]:
    return [line for line in response.text.split("\n") if line]


# ---------------------------------------------------------------- with the OpenAI SDK


@pytest.fixture
async def sdk():
    """The real SDK, talking to the real app with the real Gemini adapter."""
    settings = Settings(gemini_api_key="fake", gemini_base_url="https://gemini.test/v1")
    flash = model("gemini/flash")
    adapters = create_adapters(settings, [flash])
    app = make_app(Router({flash.id: flash}, adapters, redis_away()))
    async with openai.AsyncOpenAI(
        api_key=KEY, base_url="http://test/v1", http_client=client_for(app), max_retries=0
    ) as client:
        yield client
    await adapters["gemini"].aclose()


def gemini(*deltas: dict) -> httpx.Response:
    """A stream with Gemini's habits: usage in every chunk, and "stop" whatever happened."""
    lines = []
    for number, delta in enumerate(deltas, start=1):
        last = number == len(deltas)
        choice = {"index": 0, "delta": delta} | ({"finish_reason": "stop"} if last else {})
        usage = {"prompt_tokens": 9, "completion_tokens": number, "total_tokens": 9 + number}
        lines.append(f"data: {json.dumps({'choices': [choice], 'usage': usage})}\n\n")
    body = "".join([*lines, SSE_DONE])
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=body)


ASKS_FOR_TOOL = {
    "role": "assistant",
    "tool_calls": [
        {
            "id": "call_128",
            "type": "function",
            "function": {"name": "get_order", "arguments": '{"id":"TMT-1"}'},
            "extra_content": {"google": {"thought_signature": "EqQBCq"}},
        }
    ],
}


async def test_sdk_plain(sdk):
    with respx.mock:
        respx.post(UPSTREAM).mock(return_value=gemini({"content": "po"}, {"content": "ng"}))
        response = await sdk.chat.completions.create(model="auto", messages=HELLO)
    assert response.choices[0].message.content == "pong"
    assert response.choices[0].message.role == "assistant"
    assert response.choices[0].message.tool_calls is None
    assert response.choices[0].finish_reason == "stop"
    assert response.usage.total_tokens == 11
    assert response.model == "gemini/flash"
    assert len(response._request_id) == 32


async def test_sdk_stream_never_has_a_chunk_without_choices_unless_asked(sdk):
    ask = {"model": "auto", "messages": HELLO, "stream": True}
    with respx.mock:
        respx.post(UPSTREAM).mock(
            side_effect=lambda _: gemini({"content": "po"}, {"content": "ng"})
        )
        chunks = [c async for c in await sdk.chat.completions.create(**ask)]
        counted = [
            c
            async for c in await sdk.chat.completions.create(
                **ask, stream_options={"include_usage": True}
            )
        ]
    assert "".join(c.choices[0].delta.content for c in chunks) == "pong"
    assert [c.choices[0].finish_reason for c in chunks] == [None, "stop"]
    assert all(c.usage is None for c in chunks)
    assert len(counted) == 3
    assert counted[-1].choices == []
    assert counted[-1].usage.total_tokens == 11


@pytest.mark.parametrize("stream", [False, True])
async def test_sdk_tool_round_trip(sdk, stream):
    ask = {"model": "auto", "tools": [TOOL]}
    question = {"role": "user", "content": "Where is order TMT-1?"}
    with respx.mock:
        route = respx.post(UPSTREAM)
        route.mock(side_effect=[gemini(ASKS_FOR_TOOL, {}), gemini({"content": "Shipped."})])
        if stream:
            async with sdk.chat.completions.stream(messages=[question], **ask) as events:
                first = await events.get_final_completion()
        else:
            first = await sdk.chat.completions.create(messages=[question], **ask)
        message = first.choices[0].message
        call = message.tool_calls[0]
        assert first.choices[0].finish_reason == "tool_calls"
        assert (call.function.name, call.function.arguments) == ("get_order", '{"id":"TMT-1"}')
        assert call.id.startswith("call_") and call.id != "call_128"

        result = {"role": "tool", "tool_call_id": call.id, "content": "shipped"}
        history = [question, message, result]
        second = await sdk.chat.completions.create(messages=history, **ask)
    assert second.choices[0].message.content == "Shipped."

    _, sent_call, sent_result = json.loads(route.calls.last.request.content)["messages"]
    assert sent_call["tool_calls"][0]["id"] == sent_result["tool_call_id"] == call.id
    # Gemini refuses the conversation when this does not come back.
    assert sent_call["tool_calls"][0]["extra_content"]["google"]["thought_signature"] == "EqQBCq"


async def test_sdk_errors(sdk, traces):
    limited = httpx.Response(429, headers={"retry-after": "3"})
    with respx.mock:
        respx.post(UPSTREAM).mock(side_effect=[limited] + [httpx.Response(500)] * 2)
        for stream, error in ((True, openai.RateLimitError), (False, openai.InternalServerError)):
            with pytest.raises(error) as caught:
                await sdk.chat.completions.create(model="auto", messages=HELLO, stream=stream)
            assert caught.value.request_id == traces[-1].trace_id
    assert [(t.http_status, t.error_code) for t in traces] == [
        (429, "rate_limit_exceeded"),
        (502, "provider_unavailable"),
    ]
    with pytest.raises(openai.AuthenticationError) as caught:
        await sdk.with_options(api_key="wrong").chat.completions.create(model="x", messages=HELLO)
    assert caught.value.code == "invalid_api_key"


async def test_sdk_model_list(sdk):
    models = [entry async for entry in await sdk.models.list()]
    ours = [(name, "tomato") for name in ("auto", "cheapest", "fastest", "best")]
    assert [(m.id, m.owned_by) for m in models] == [*ours, ("gemini/flash", "gemini")]


async def test_the_model_list_needs_a_key():
    async with client_for(make_app(make_router(FakeAdapter("groq")))) as client:
        assert (await client.get("/v1/models")).status_code == 401


# ---------------------------------------------------------------- the bytes of a stream


async def test_a_stream_ends_with_done():
    response = await chat(FakeAdapter("groq", *WORKS), stream=True)
    assert response.headers["content-type"].startswith("text/event-stream")
    events = events_of(response)
    assert all(event.startswith("data: ") for event in events)
    assert events[-1] == "data: [DONE]"
    assert len(events) == 3


async def test_a_total_failure_before_the_first_byte_has_a_real_status():
    broken = FakeAdapter("groq", fail(FailureKind.RETRYABLE))
    response = await chat(broken, FakeAdapter("nvidia", fail(FailureKind.TIMEOUT)), stream=True)
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "provider_unavailable"


async def test_a_failure_after_the_first_byte_is_one_error_event(traces):
    groq = FakeAdapter("groq", say("hel"), fail(FailureKind.RETRYABLE))
    nvidia = FakeAdapter("nvidia", *WORKS)
    response = await chat(groq, nvidia, stream=True)
    assert response.status_code == 200
    first, last = events_of(response)  # no [DONE], because the answer is not complete
    assert json.loads(first.removeprefix("data: "))["choices"][0]["delta"]["content"] == "hel"
    assert json.loads(last.removeprefix("data: "))["error"]["code"] == "provider_unavailable"
    assert nvidia.requests == []  # too late to switch
    [trace] = traces
    assert (trace.status, trace.error_code) == ("partial", "provider_unavailable")
    assert trace.attempts[0].outcome == "retryable"
    assert trace.tokens_out == 1 and trace.usage_estimated


@pytest.mark.parametrize("stream", [False, True])
async def test_an_empty_answer_reaches_the_caller_only_when_there_is_no_other(traces, stream):
    groq, nvidia = FakeAdapter("groq", *EMPTY), FakeAdapter("nvidia", *WORKS)
    response = await chat(groq, nvidia, max_tokens=10, stream=stream)
    assert response.headers["x-request-id"] == traces[0].trace_id
    assert "hel" in response.text and "length" not in response.text

    response = await chat(groq, max_tokens=10, stream=stream)
    assert response.status_code == 200
    assert '"finish_reason":"length"' in response.text
    assert response.text.endswith("data: [DONE]\n\n") == stream
    assert (traces[1].status, traces[1].tokens_out) == ("ok", 10)


async def test_usage_is_estimated_for_a_caller_who_asks_when_the_provider_is_silent():
    groq = FakeAdapter("groq", say("x" * 40, "stop"))
    response = await chat(groq, stream=True, stream_options={"include_usage": True})
    usage = json.loads(events_of(response)[-2].removeprefix("data: "))["usage"]
    assert usage["completion_tokens"] == 10


async def test_a_caller_who_leaves_while_the_headers_go_out(traces):
    """The generator that relays the stream then never runs, so nothing in it can clean up."""
    groq = FakeAdapter("groq", *WORKS)
    body = json.dumps({"messages": HELLO, "stream": True}).encode()
    scope = {
        "type": "http",
        "asgi": {"spec_version": "2.3"},
        "method": "POST",
        "path": "/v1/chat/completions",
        "query_string": b"",
        "headers": [(b"authorization", AUTH["authorization"].encode())],
    }
    messages = [{"type": "http.request", "body": body}]

    async def receive():
        return messages.pop() if messages else await asyncio.Event().wait()

    async def send(_message):
        raise OSError("the caller is gone")

    with pytest.raises(OSError, match="gone"):
        await make_app(make_router(groq))(scope, receive, send)
    assert groq.closed == 1
    [trace] = traces
    assert (trace.status, trace.error_code) == ("partial", "client_disconnected")


# ---------------------------------------------------------------- bad requests


async def test_a_deploy_that_stops_a_request_still_pays_for_what_was_written(traces):
    groq = FakeAdapter("groq", say("Hello"), 30)
    transport = httpx.ASGITransport(app=make_app(make_router(groq)))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        body = {"messages": HELLO}
        request = asyncio.create_task(client.post("/v1/chat/completions", json=body, headers=AUTH))
        await asyncio.sleep(0.3)
        request.cancel()
        await asyncio.wait([request])
    [trace] = traces
    assert (trace.status, trace.tokens_out > 0, trace.cost_inr > 0) == ("error", True, True)
    assert groq.closed == 1


async def test_the_key_is_checked_before_the_body():
    response = await chat(FakeAdapter("groq"), headers={}, content="{broken")
    assert response.status_code == 401
    assert response.json()["error"]["type"] == "invalid_request_error"


@pytest.mark.parametrize(
    ("content", "problem"),
    [
        ("", "Invalid JSON"),
        ("{broken", "Invalid JSON"),
        ("[]", "should be an object"),
        ("{}", "messages must not be empty"),
        ('{"messages": [{"role": "robot", "content": "98765 43210"}]}', "messages.0.role"),
        ('{"prompt": {"id": "refund-agent"}}', "prompt"),
    ],
)
async def test_a_bad_body_is_a_400_that_names_the_field_but_not_the_value(content, problem):
    response = await chat(FakeAdapter("groq"), content=content)
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "invalid_request"
    assert problem in error["message"]
    assert "98765" not in error["message"]


async def test_the_content_type_does_not_matter():
    headers = {**AUTH, "content-type": "text/plain"}
    assert (await chat(FakeAdapter("groq", *WORKS), headers=headers)).status_code == 200


# ---------------------------------------------------------------- traces


@pytest.mark.parametrize("stream", [False, True])
async def test_one_trace_for_a_good_request(traces, stream):
    headers = {**AUTH, "X-Tomato-Session": "session-1"}
    groq = FakeAdapter("groq", *WORKS)
    response = await chat(groq, headers=headers, model="auto", stream=stream)
    [trace] = traces
    assert response.headers["x-request-id"] == trace.trace_id
    assert (trace.team_id, trace.key_id, trace.session_id) == (3, 7, "session-1")
    assert (trace.requested_model, trace.provider, trace.model) == ("auto", "groq", "groq/one")
    assert (trace.status, trace.http_status, trace.error_code) == ("ok", 200, None)
    assert (trace.tokens_in, trace.tokens_out, trace.usage_estimated) == (10, 5, False)
    assert trace.cost_inr == 10 * 1 + 5 * 2
    assert [a.outcome for a in trace.attempts] == ["ok"]
    assert (trace.ttfb_ms is not None) == stream
    assert type(trace).from_json(trace.to_json()) == trace


async def test_overhead_leaves_out_the_time_spent_waiting_for_providers(traces):
    slow = FakeAdapter("groq", 0.1, fail(FailureKind.TIMEOUT))
    nvidia = FakeAdapter("nvidia", 0.1, say("a"), 0.1, *WORKS)
    await chat(slow, nvidia, stream=True)
    [trace] = traces
    assert trace.latency_ms > 280
    assert trace.ttfb_ms == pytest.approx(200, abs=60)
    assert [a.latency_ms for a in trace.attempts] == pytest.approx([100, 200], abs=40)
    assert 0 < trace.overhead_ms < 60


@pytest.mark.parametrize(
    ("request_fields", "status", "code"),
    [
        ({"headers": {}}, 401, "invalid_api_key"),
        ({"content": "{}"}, 400, "invalid_request"),
        ({"max_tokens": 10**9}, 400, "invalid_request"),
        ({"n": 10**30}, 400, "invalid_request"),
        ({"max_tokens": int("9" * 4300)}, 400, "invalid_request"),
    ],
)
async def test_one_trace_for_a_refused_request(traces, request_fields, status, code):
    response = await chat(FakeAdapter("groq", *WORKS), **request_fields)
    [trace] = traces
    assert response.status_code == trace.http_status == status
    assert (trace.status, trace.error_code, trace.attempts) == ("error", code, [])
    assert response.headers["x-request-id"] == trace.trace_id


async def test_a_bug_of_ours_is_a_500_and_still_traced(traces):
    response = await chat(FakeAdapter("groq", RuntimeError(f"bug near {KEY}")))
    assert response.status_code == 500
    assert KEY not in response.text
    [trace] = traces
    assert response.headers["x-request-id"] == trace.trace_id
    assert (trace.status, trace.http_status, trace.error_code) == ("error", 500, "internal_error")


async def test_a_plain_tool_call_has_null_content():
    response = await chat(FakeAdapter("groq", call_tool('{"id": 1}'), count(1, 1)), tools=[TOOL])
    message = response.json()["choices"][0]["message"]
    assert message["content"] is None
    assert message["tool_calls"][0]["function"] == {"name": "get_order", "arguments": '{"id": 1}'}


@pytest.mark.parametrize(
    "extra",
    [
        '"temperature": NaN',
        '"temperature": 1e999',
        '"tools": [{"function": {"name": "f", "parameters": {"default": 1e999}}}]',
    ],
    ids=["NaN", "too large", "too large in a tool"],
)
async def test_what_json_cannot_say_is_the_callers_mistake(extra):
    """A 500 would make the SDK repeat the request."""
    groq = FakeAdapter("groq", *WORKS)
    body = '{"messages": [{"role": "user", "content": "hi"}], ' + extra + "}"
    response = await chat(groq, content=body)
    assert (response.status_code, response.json()["error"]["code"]) == (400, "invalid_request")
    assert "JSON does not allow" in response.json()["error"]["message"]
    assert groq.requests == []


@pytest.mark.parametrize("depth", [50, 150, 300, 100_000])
async def test_deep_nesting_is_never_a_500(depth):
    """How deep is too deep differs: about 100 levels on Windows and 200 on Linux."""
    schema = '{"a":' * depth + "1" + "}" * depth
    tools = '[{"function": {"name": "f", "parameters": ' + schema + "}}]"
    body = '{"messages": [{"role": "user", "content": "hi"}], "tools": ' + tools + "}"
    response = await chat(FakeAdapter("groq", *WORKS), content=body)
    allowed = {50: {200}, 150: {200, 400}}.get(depth, {400})
    assert response.status_code in allowed


async def test_the_whole_answer_has_the_time_the_provider_started_it():
    groq = FakeAdapter("groq", *(chunk.model_copy(update={"created": 123}) for chunk in WORKS))
    assert (await chat(groq)).json()["created"] == 123
    response = await chat(groq, stream=True, stream_options={"include_usage": True})
    events = [json.loads(event[6:]) for event in events_of(response)[:-1]]
    assert events[-1]["choices"] == []  # the usage chunk, which is ours
    assert [event["created"] for event in events] == [123] * len(events)


async def test_a_failure_while_counting_does_not_lose_the_trace(traces, monkeypatch):
    def broken(*_):
        raise RuntimeError

    monkeypatch.setattr(gateway.main, "cost_inr", broken)
    await chat(FakeAdapter("groq", *WORKS))
    assert len(traces) == 1
