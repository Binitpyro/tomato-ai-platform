"""Guardrails: what leaves the gateway, what is refused, and what the caller gets back."""

import asyncio
import json
import logging
import re
import sys
import time
from contextlib import suppress
from decimal import Decimal

import httpx
import pytest
from starlette.datastructures import Headers
from test_gateway_disconnect import running
from test_gateway_fakes import (
    AUTH,
    EMPTY,
    KEY,
    KEY_ROW,
    TOOL,
    FakeAdapter,
    count,
    fail,
    make_app,
    make_router,
    say,
)

import gateway.main
from common.errors import GatewayError
from common.pii import PrivateData
from common.providers.base import FailureKind
from common.schemas import ChatChunk, ChatRequest, ChunkChoice, Delta, FunctionDelta, ToolCallDelta
from common.trace import new_trace
from gateway import embed, guard
from gateway.auth import Caller, hash_key
from gateway.router import Call

PERSONAL = {
    "phone": "9876543210",
    "phone with country code": "+91 98765 43210",
    "phone in Hindi digits": "९८७६५४३२१०",
    "email": "priya.sharma@example.com",
    "aadhaar": "2345 6789 0123",
    "pan": "ABCDE1234F",
}
PHONE, EMAIL = PERSONAL["phone"], PERSONAL["email"]


@pytest.fixture
def traces(monkeypatch) -> list:
    events: list = []
    monkeypatch.setattr(gateway.main, "emit", events.append)
    return events


class Scripted(FakeAdapter):
    """Plays another list of steps for every call. The last one is repeated."""

    def __init__(self, *answers) -> None:
        super().__init__("groq")
        self.answers = answers

    async def stream(self, req: ChatRequest):
        self.steps = self.answers[min(len(self.requests), len(self.answers) - 1)]
        async for chunk in super().stream(req):
            yield chunk


class Echo(FakeAdapter):
    """Repeats the last message, three letters at a time."""

    async def stream(self, req: ChatRequest):
        text = req.messages[-1].text
        self.steps = [say(text[i : i + 3]) for i in range(0, len(text), 3)] + [say("", "stop")]
        async for chunk in super().stream(req):
            yield chunk


async def post(adapter: FakeAdapter, body: dict, topics=(), headers=None) -> httpx.Response:
    app = make_app(make_router(adapter))
    app.state.db.keys = {hash_key(KEY): {**KEY_ROW, "blocked_topics": list(topics)}}
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post(
            "/v1/chat/completions", json=body, headers=AUTH | (headers or {}), timeout=20
        )


def user(content) -> dict:
    return {"role": "user", "content": content}


def chunks_of(response: httpx.Response) -> list[dict]:
    lines = [line[6:] for line in response.text.split("\n") if line]
    assert lines.pop() == "[DONE]"
    return [json.loads(line) for line in lines]


def text_of(response: httpx.Response) -> str:
    if "event-stream" not in response.headers["content-type"]:
        return response.json()["choices"][0]["message"]["content"]
    choices = [choice for chunk in chunks_of(response) for choice in chunk["choices"]]
    return "".join(choice["delta"].get("content") or "" for choice in choices)


def new_call(**fields) -> Call:
    return Call(ChatRequest(**fields), Caller(**KEY_ROW), Headers(), new_trace())


# ---------------------------------------------------------------- hiding


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("secret", PERSONAL.values(), ids=PERSONAL)
async def test_only_the_caller_sees_personal_data(traces, caplog, secret, stream):
    caplog.set_level(logging.DEBUG)
    echo = Echo("groq")
    question = f"Order TMT-104233 of {secret}, please."
    body = {"messages": [user(question)], "stream": stream, "model": secret}
    response = await post(echo, body, headers={"x-tomato-session": f"chat-{secret}".encode()})
    assert text_of(response) == question

    [sent], [trace] = echo.requests, traces
    # `model` was replaced by the router, so everything the provider gets is in here.
    assert "TMT-104233" in sent.messages[0].text
    for place in (sent.model_dump_json(), trace.to_json(), caplog.text):
        assert re.sub("[ -]", "", secret) not in re.sub("[ -]", "", place)
    assert trace.redacted_preview.startswith("Order TMT-104233 of [")


async def test_an_error_does_not_quote_personal_data(traces, caplog):
    caplog.set_level(logging.DEBUG)
    broken = {"type": "json_schema", "json_schema": {"name": "x", "schema": {"type": PHONE}}}
    for adapter, body in (
        (FakeAdapter("groq", fail(FailureKind.RETRYABLE)), {}),
        (FakeAdapter("groq", RuntimeError(f"bug near {PHONE}")), {}),
        (FakeAdapter("groq"), {"response_format": broken}),
        (Scripted([say(f'"{PHONE}"', "stop")]), {"response_format": {"type": "json_object"}}),
    ):
        response = await post(adapter, {"messages": [user(f"I am {PHONE}")], **body})
        assert response.is_error
        assert PHONE not in response.text + caplog.text + traces[-1].to_json()


def test_every_text_is_hidden_and_nothing_else_changes():
    picture = {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{PHONE}"}}
    history = {"id": PHONE, "function": {"name": PHONE, "arguments": json.dumps({"to": EMAIL})}}
    schema = {
        "type": "object",
        "description": f"Ask {EMAIL}.",
        "properties": {
            PHONE: {"type": "string", "enum": [EMAIL, "none"], "pattern": f"^{EMAIL}$"},
            "pattern": {"type": "string", "description": f"Not {PHONE}."},
            "number": {"type": "integer", "maximum": 9999999999},
        },
        "required": [PHONE],
    }
    call = new_call(
        messages=[
            {"role": "system", "content": f"The customer is {EMAIL}."},
            {**user([{"type": "text", "text": f"I am {PHONE}."}, picture]), "name": PHONE},
            {"role": "assistant", "tool_calls": [history]},
            {"role": "tool", "tool_call_id": PHONE, "content": f"Paid by {EMAIL}"},
            {"role": "assistant", "content": [{"type": "refusal", "refusal": f"Not {PHONE}"}]},
        ],
        tools=[{"function": {"name": PHONE, "description": EMAIL, "parameters": schema}}],
        response_format={"type": "json_schema", "json_schema": {"name": PHONE, "schema": schema}},
        stop=[PHONE],
    )
    guard.hide_personal_data(call)
    sent = call.req.model_dump(exclude_none=True)
    system, question, assistant, result, refusal = sent["messages"]
    assert system["content"] == "The customer is [EMAIL_1]."
    assert question["content"] == [{"type": "text", "text": "I am [PHONE_1]."}, picture]
    assert "name" not in question
    [tool_call] = assistant["tool_calls"]
    assert (tool_call["id"], tool_call["function"]["name"]) == (PHONE, PHONE)
    assert json.loads(tool_call["function"]["arguments"]) == {"to": "[EMAIL_1]"}
    assert (result["tool_call_id"], result["content"]) == (PHONE, "Paid by [EMAIL_1]")
    assert refusal["content"][0]["refusal"] == "Not [PHONE_1]"
    hidden = {
        "type": "object",
        "description": "Ask [EMAIL_1].",
        "properties": {
            PHONE: {"type": "string", "enum": ["[EMAIL_1]", "none"]},  # no pattern: TEXT_RULES
            "pattern": {"type": "string", "description": "Not [PHONE_1]."},
            "number": {"type": "integer", "maximum": 9999999999},
        },
        "required": [PHONE],
    }
    function = sent["tools"][0]["function"]
    assert function == {"name": PHONE, "description": "[EMAIL_1]", "parameters": hidden}
    assert sent["response_format"]["json_schema"] == {"name": PHONE, "schema": hidden}
    assert sent["stop"] == ["[PHONE_1]"]
    assert call.private.found
    assert PHONE not in repr(call.private) + (call.trace.redacted_preview or "")


SPELLINGS = [
    "9876543210",
    "98765\u00a043210",
    "98765\u201343210",
    "+91 (98765) 43210",
    "98765  43210",
    "९८७६५४३२१०",
]


@pytest.mark.parametrize("spelling", SPELLINGS)
async def test_no_spelling_leaves_through_any_field(traces, spelling):
    """Everything that a provider or a trace gets, reduced to its digits, never holds the number."""
    text = f"Call {spelling}."
    file = {"type": "file", "file": {"filename": f"{spelling}.pdf", "file_data": "JVBERi0="}}
    history = {
        "id": "c1",
        "function": {"name": "call", "arguments": json.dumps({"to": spelling, "id": int(PHONE)})},
        "extra_content": {"note": [text], "google": {"thought_signature": "c2ln"}},
    }
    values = {"enum": [int(PHONE), spelling], "default": int(PHONE), "examples": [{"a": spelling}]}
    schema = {
        "type": "object",
        "description": text,
        "properties": {"to": values, "n": {"const": int(PHONE)}},
        "required": ["to"],
    }
    body = {
        "messages": [
            {"role": "system", "content": text},
            user([{"type": "text", "text": text}, file]),
            {"role": "assistant", "content": None, "tool_calls": [history]},
            {"role": "tool", "tool_call_id": "c1", "content": text},
            user(text),
        ],
        "tools": [{"function": {"name": "call", "description": text, "parameters": schema}}],
        "response_format": {"type": "json_schema", "json_schema": {"name": "x", "schema": schema}},
        "stop": [text],
    }
    # The first answer does not fit, so that a repair quotes it.
    groq = Scripted(says('{"x": "1[PHONE_1]"}'), says('{"to": "[PHONE_1]"}'))
    response = await post(groq, body)
    assert response.status_code == 200, response.text
    assert len(groq.requests) == 2
    for place in [*(request.model_dump_json() for request in groq.requests), traces[0].to_json()]:
        assert PHONE not in "".join(str(int(c)) for c in place if c.isdecimal())
    sent = groq.requests[0].model_dump_json()
    assert '"file_data":"JVBERi0="' in sent and '"thought_signature":"c2ln"' in sent


def test_a_request_without_personal_data_stays_as_it_is():
    fields = {"messages": [user([{"type": "text", "text": ""}]), user("Where is TMT-104233?")]}
    call = new_call(**fields)
    guard.hide_personal_data(call)
    assert call.req == ChatRequest(**fields)
    assert not call.private.found
    assert call.trace.redacted_preview == "Where is TMT-104233?"


def test_the_preview_is_short_and_postgres_can_store_it():
    call = new_call(messages=[user("first"), user("a\0b" + "x" * 500), {"role": "assistant"}])
    guard.hide_personal_data(call)
    assert call.trace.redacted_preview == "ab" + "x" * 197


# ---------------------------------------------------------------- giving it back in a stream


def private_with(*values: str) -> PrivateData:
    private = PrivateData()
    for value in values:
        private.hide(value)
    return private


def send_through(private: PrivateData, chunks: list[ChatChunk]) -> list[ChunkChoice]:
    """The choices the caller gets, after checking what must be true for every stream."""
    restorer = guard.ChunkRestorer(private)
    sent = [part for chunk in chunks for part in restorer.feed(chunk)]
    assert all(chunk.choices for chunk in sent), "clients read chunk.choices[0] without checking"
    finished = set()
    for choice in (choice for chunk in sent for choice in chunk.choices):
        assert choice.index not in finished, "nothing may come after the finish reason"
        assert choice.finish_reason or choice.delta != Delta(), "a chunk without anything in it"
        if choice.finish_reason:
            finished.add(choice.index)
    return [choice for chunk in sent for choice in chunk.choices]


def piece(text: str | None = None, index: int = 0, finish=None, calls=None) -> ChatChunk:
    delta = Delta(content=text, tool_calls=calls)
    choice = ChunkChoice(index=index, delta=delta, finish_reason=finish)
    return ChatChunk(id="c", model="m", choices=[choice])


@pytest.mark.parametrize("finish_alone", [True, False])
@pytest.mark.parametrize("written", ["[PHONE_1]", "PHONE_1"])
@pytest.mark.parametrize("after", ["", ", ok?"])
def test_a_placeholder_can_be_cut_anywhere(written, after, finish_alone):
    private, text = private_with(PHONE), f"Call {written}{after}"
    for cut in range(len(text) + 1):
        last = [piece(text[cut:]), piece(finish="stop")]
        if finish_alone is False:
            last = [piece(text[cut:], finish="stop")]
        choices = send_through(private, [piece(text[:cut]), *last])
        assert "".join(c.delta.content or "" for c in choices) == f"Call {PHONE}{after}", cut
        assert choices[-1].finish_reason == "stop"


def test_choices_and_tool_calls_do_not_mix():
    private = private_with(PHONE, EMAIL)

    def call(number: int, arguments: str, **start) -> list[ToolCallDelta]:
        function = FunctionDelta(arguments=arguments, name=start.pop("name", None))
        return [ToolCallDelta(index=number, function=function, **start)]

    choices = send_through(
        private,
        [
            piece("To [PHO", 0),
            piece("At [EMA", 1),
            piece("NE_1]", 0),
            piece("IL_1]", 1, "stop"),
            piece(calls=call(0, "", id="a", name="f")),
            piece(calls=call(0, '{"x": "[PHONE')),
            piece(calls=call(1, '{"y": "[EMAIL', id="b", name="g")),
            piece(calls=call(0, '_1]"}')),
            piece(calls=call(1, '_1]"}')),
            piece(finish="tool_calls"),
        ],
    )
    texts, arguments = {0: "", 1: ""}, {0: "", 1: ""}
    for choice in choices:
        texts[choice.index] += choice.delta.content or ""
        for delta in choice.delta.tool_calls or []:
            arguments[delta.index] += delta.function.arguments
    assert texts == {0: f"To {PHONE}", 1: f"At {EMAIL}"}
    assert [json.loads(text) for text in arguments.values()] == [{"x": PHONE}, {"y": EMAIL}]

    # The first call of one choice and the first call of another.
    chunks = [
        piece(index=index, calls=call(0, part, id="a", name="f"))
        for part in ('["[PHO', 'NE_1]"]')
        for index in (0, 1)
    ]
    ends = [piece(index=index, finish="tool_calls") for index in (0, 1)]
    calls = {0: "", 1: ""}
    for choice in send_through(private, chunks + ends):
        for delta in choice.delta.tool_calls or []:
            calls[choice.index] += delta.function.arguments
    assert calls == {0: f'["{PHONE}"]', 1: f'["{PHONE}"]'}


def test_arguments_that_end_too_early_are_still_sent():
    delta = ToolCallDelta(index=0, id="a", function=FunctionDelta(name="f", arguments='{"x": "[PH'))
    choices = send_through(private_with(PHONE), [piece(calls=[delta]), piece(finish="length")])
    parts = [call.function.arguments for c in choices for call in c.delta.tool_calls or []]
    assert "".join(parts) == '{"x": "[PH'


@pytest.mark.parametrize("stream", [False, True])
async def test_two_choices_each_get_their_values_back(stream):
    chunks = [piece("A [PHO", 0), piece("B [PHO", 1), piece("NE_1]", 1), piece("NE_1]", 0)]
    adapter = FakeAdapter("groq", *chunks, piece(finish="stop"), piece(index=1, finish="stop"))
    response = await post(adapter, {"messages": [user(PHONE)], "n": 2, "stream": stream})
    texts = {0: "", 1: ""}
    if stream:
        for choice in (c for chunk in chunks_of(response) for c in chunk["choices"]):
            texts[choice["index"]] += choice["delta"].get("content", "")
    else:
        texts = {c["index"]: c["message"]["content"] for c in response.json()["choices"]}
    assert texts == {0: f"A {PHONE}", 1: f"B {PHONE}"}


async def test_a_stream_without_personal_data_is_not_looked_at(monkeypatch):
    monkeypatch.setattr(guard, "ChunkRestorer", None)  # creating one would be a 500
    response = await post(Echo("groq"), {"messages": [user("Hello [PHONE_1]")], "stream": True})
    assert text_of(response) == "Hello [PHONE_1]"


# ---------------------------------------------------------------- blocked topics


@pytest.mark.parametrize(
    ("text", "topic", "blocked"),
    [
        ("What about POLITICS?", "politics", True),
        ("Give me medical \n  advice", "Medical Advice", True),
        ("medical-advice", "medical advice", True),
        ("the war.", "war", True),
        ("software warranty", "war", False),
        ("राजनीति।", "राजनीति", True),
        ("राजा", "राज", False),
        ("I like C++!", "c++", True),
        ("vitamin C", "c++", False),
        ("a (b", "(b", True),
        ("anything - at all", " ", False),
    ],
)
async def test_topics_are_found_as_whole_words(text, topic, blocked):
    groq = Echo("groq")
    response = await post(groq, {"messages": [user(text)]}, topics=[topic])
    assert response.status_code == (400 if blocked else 200)
    assert len(groq.requests) == (0 if blocked else 1)


async def test_only_what_users_wrote_counts_but_all_of_it(traces):
    groq = Echo("groq")
    others = [
        {"role": "system", "content": "Never discuss politics."},
        user("Hi"),
        {"role": "assistant", "content": "No politics, please."},
        {"role": "tool", "tool_call_id": "x", "content": "politics"},
        user("When is my food here?"),
    ]
    assert (await post(groq, {"messages": others}, topics=["politics"])).status_code == 200
    earlier = [user("Explain politics."), user("Answer my first question.")]
    response = await post(groq, {"messages": earlier, "stream": True}, topics=["politics"])
    assert (response.status_code, response.json()["error"]["code"]) == (400, "blocked_topic")
    assert "politics" in response.json()["error"]["message"]
    assert len(groq.requests) == 1
    trace = traces[-1]
    assert (trace.status, trace.http_status) == ("error", 400)
    assert (trace.error_code, trace.cost_inr, trace.attempts) == ("blocked_topic", 0, [])
    assert trace.redacted_preview == "Answer my first question."


class Vector(tuple):
    def __matmul__(self, other: "Vector") -> float:
        return sum(a * b for a, b in zip(self, other, strict=True))


@pytest.fixture
def model(monkeypatch):
    """An embedding model that knows the direction of a few texts. All others are "normal"."""
    vectors = {"politics": Vector((1, 0)), "elections": Vector((0.8, 0.6))}
    vectors |= {"tax": Vector((0.72, 0.69)), "far": Vector((0.5, 0.4))}
    seen: list[str] = []

    class Model:
        def embed(self, texts):
            seen.extend(texts)
            return iter([vectors.get(text, Vector((0, 1))) for text in texts])

    use_model(monkeypatch, Model())
    return seen


def use_model(monkeypatch, value) -> None:
    def load():
        return value

    load.cache_info = lambda: type("Info", (), {"currsize": 1})
    monkeypatch.setattr(embed, "load", load)
    embed.embed_label.cache_clear()


@pytest.mark.parametrize(
    ("text", "status"),
    [
        ("elections", 400),  # 0.80 to the topic, 0.60 to normal subjects
        ("tax", 200),  # 0.72 and 0.69: not clear enough
        ("far", 200),  # 0.50 and 0.40: nearer to the topic, but near to nothing
        ("pizza", 200),
    ],
)
async def test_a_topic_that_is_meant_but_not_named(model, text, status):
    response = await post(Echo("groq"), {"messages": [user(text)]}, topics=["politics"])
    assert response.status_code == status


async def test_the_model_is_asked_only_when_it_has_to_be(model):
    groq = Echo("groq")
    await post(groq, {"messages": [user("elections")]})  # the team blocks nothing
    await post(groq, {"messages": [user("politics")]}, topics=["politics"])  # found as a word
    assert model == []
    long = "x" * 5000 + PHONE
    for _ in range(2):
        await post(groq, {"messages": [user("first"), user(long)]}, topics=["politics"])
    assert model.count("politics") == 1  # kept in memory
    asked = [text for text in model if text.startswith("x")]
    assert len(asked) == 2 and len(asked[0]) == guard.MEANING_CHARS
    assert not [text for text in model if PHONE in text]


async def test_a_slow_or_broken_model_does_not_stop_the_request(monkeypatch, caplog):
    class Slow:
        def embed(self, _):
            time.sleep(0.5)
            raise RuntimeError(f"near {PHONE}")

    use_model(monkeypatch, Slow())
    body = {"messages": [user("elections")]}
    for limit_s, reason in ((0.05, "took too long"), (5, "RuntimeError")):
        monkeypatch.setattr(embed, "TIME_LIMIT_S", limit_s)
        started = time.perf_counter()
        assert (await post(Echo("groq"), body, topics=["politics"])).status_code == 200
        assert reason in caplog.text
        assert limit_s > 1 or time.perf_counter() - started < 0.4
    assert PHONE not in caplog.text


async def test_without_a_model_topics_are_still_found_as_words(monkeypatch, caplog):
    monkeypatch.setitem(sys.modules, "fastembed", None)  # the import fails
    embed.load.cache_clear()
    try:
        for text, status in (("elections", 200), ("politics", 400), ("tax", 200)):
            response = await post(Echo("groq"), {"messages": [user(text)]}, topics=["politics"])
            assert response.status_code == status
    finally:
        embed.load.cache_clear()
    assert caplog.text.count("no model") == 1


# ---------------------------------------------------------------- JSON output

SCHEMA = {
    "type": "object",
    "properties": {"id": {"type": "string"}, "phone": {"type": "string", "pattern": r"^\d{10}$"}},
    "required": ["id"],
    "additionalProperties": False,
}
GOOD, BAD = '{"id": "TMT-1"}', '{"id": 5}'


def wants(schema=SCHEMA, **fields) -> dict:
    wanted = {"type": "json_schema", "json_schema": {"name": "order", "schema": schema}}
    return {"messages": [user("Which order?")], "response_format": wanted, **fields}


def says(text: str, tokens: int = 5) -> list:
    middle = len(text) // 2
    return [say(text[:middle]), say(text[middle:], "stop"), count(10, tokens)]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "text", [GOOD, f"```json\n{GOOD}\n```", f"```\n{GOOD}```", f"\n```JSON {GOOD} ```\n\n"]
)
async def test_good_json_needs_no_repair(traces, text, stream):
    groq = Scripted(says(text))
    response = await post(groq, wants(stream=stream, stream_options={"include_usage": True}))
    assert text_of(response) == GOOD
    assert len(groq.requests) == 1
    [trace] = traces
    assert (trace.status, trace.repair_attempted, trace.tokens_out) == ("ok", False, 5)


async def test_a_collected_answer_still_looks_like_a_stream():
    body = wants(stream=True, stream_options={"include_usage": True})
    *parts, usage = chunks_of(await post(Scripted(says(GOOD)), body))
    choices = [chunk["choices"][0] for chunk in parts]
    assert choices[0]["delta"] == {"role": "assistant", "content": GOOD}
    assert [choice["finish_reason"] for choice in choices] == [None, "stop"]
    assert (usage["choices"], usage["usage"]["total_tokens"]) == ([], 15)
    assert {chunk["model"] for chunk in [*parts, usage]} == {"groq/one"}


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("bad", [BAD, "Sure, here it is!", '{"id": "x"', '{"id": NaN}', "[" * 5000])
async def test_one_repair(traces, bad, stream):
    groq = Scripted(says(bad, 7), says(GOOD, 5))
    response = await post(groq, wants(stream=stream))
    assert text_of(response) == GOOD
    first, second = groq.requests
    question, answer, correction = second.messages
    assert [question] == first.messages
    assert (answer.role, answer.content, correction.role) == ("assistant", bad, "user")
    assert "cannot be used" in correction.content and len(correction.content) < 1000
    assert second.response_format == first.response_format
    [trace] = traces
    assert (trace.status, trace.repair_attempted, len(trace.attempts)) == ("ok", True, 2)
    # Both answers are in the bill: 2 * 10 tokens for ₹1 and 7 + 5 tokens for ₹2.
    assert (trace.tokens_in, trace.tokens_out, trace.cost_inr) == (20, 12, Decimal(44))


@pytest.mark.parametrize("stream", [False, True])
async def test_json_that_stays_broken_is_a_422_with_both_answers_paid(traces, stream):
    groq = Scripted(says(BAD))
    response = await post(groq, wants(stream=stream))
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "schema_validation_failed" and "$.id" in error["message"]
    assert len(groq.requests) == 2
    [trace] = traces
    assert (trace.status, trace.error_code) == ("error", "schema_validation_failed")
    assert (trace.tokens_in, trace.tokens_out, trace.model) == (20, 10, "groq/one")


@pytest.mark.parametrize("second", [[fail(FailureKind.UNAVAILABLE)], [say("{"), 30]])
async def test_a_repair_that_gets_no_answer_is_a_422_too(traces, monkeypatch, second):
    monkeypatch.setattr(gateway.main, "TOTAL_TIMEOUT_S", 0.3)  # for both calls together
    groq = Scripted(says(BAD), second)
    response = await post(groq, wants())
    assert (response.status_code, len(groq.requests)) == (422, 2)
    assert "could not be repaired" in response.json()["error"]["message"]
    [trace] = traces
    begun = len(second) > 1  # an answer that has begun is paid for, although it never ended
    assert (trace.tokens_out, trace.repair_attempted) == (6 if begun else 5, True)
    assert groq.closed == 2


async def test_an_empty_answer_is_not_json(traces):
    groq = Scripted(EMPTY, says(GOOD))
    assert text_of(await post(groq, wants())) == GOOD
    assert groq.requests[1].messages[1].content == "(empty)"
    response = await post(Scripted(EMPTY), wants())
    assert response.status_code == 422
    assert (traces[-1].tokens_in, traces[-1].tokens_out) == (160, 20)


async def test_the_real_values_are_checked_but_never_sent():
    """The pattern fits only the real number, and the repair must not show it to a provider."""
    good = '{"id": "a", "phone": "[PHONE_1]"}'
    body = wants() | {"messages": [user(f"I am {PHONE}")]}
    groq = Scripted(says(good))
    assert json.loads(text_of(await post(groq, body))) == {"id": "a", "phone": PHONE}
    assert len(groq.requests) == 1

    groq = Scripted(says(f'{{"id": PHONE_1, "mail": "{EMAIL}"}}'), says(good))
    assert json.loads(text_of(await post(groq, body))) == {"id": "a", "phone": PHONE}
    sent = groq.requests[1].model_dump_json()
    assert "[PHONE_1]" in sent and "[EMAIL_1]" in sent
    assert PHONE not in sent and EMAIL not in sent


async def test_a_hidden_number_fits_where_the_schema_wants_a_number():
    phone = {"type": "integer"}
    schema = {"type": "object", "properties": {"phone": phone, "all": {"items": phone}}}
    groq = Scripted(says('{"phone": "[PHONE_1]", "all": ["[PHONE_1]", 5]}'))
    body = wants(schema) | {"messages": [user(f"I am {PHONE}")]}
    number = int(PHONE)
    assert json.loads(text_of(await post(groq, body))) == {"phone": number, "all": [number, 5]}
    assert len(groq.requests) == 1


@pytest.mark.parametrize("private", [True, False])
def test_rules_that_no_placeholder_fits_are_not_sent(private):
    """Or a provider that enforces them makes the model invent a number."""
    field = {"type": "string", "pattern": r"^\d{10}$", "maxLength": 10}
    schema = {"type": "object", "properties": {"phone": field, "format": {"type": "string"}}}
    call = new_call(
        messages=[user(f"I am {PHONE}" if private else "Hi")],
        response_format={"type": "json_schema", "json_schema": {"name": "x", "schema": schema}},
    )
    check = guard.json_check(call.req)
    guard.hide_personal_data(call)
    sent = call.req.response_format.json_schema["schema"]["properties"]
    assert sent["phone"] == ({"type": "string"} if private else field)
    assert "format" in sent
    assert check._errors({"phone": PHONE}) == [] != check._errors({"phone": "12"})


async def test_an_allowed_value_that_is_personal_data():
    schema = {"type": "object", "properties": {"to": {"enum": [EMAIL, "nobody"]}}}
    groq = Scripted(says('{"to": "[EMAIL_1]"}'))
    assert json.loads(text_of(await post(groq, wants(schema)))) == {"to": EMAIL}
    assert EMAIL not in groq.requests[0].model_dump_json()


@pytest.mark.parametrize("bad_one", [0, 1])
async def test_every_choice_has_to_fit(bad_one):
    def two(*texts):
        return [piece(text, index, "stop") for index, text in enumerate(texts)]

    texts = [GOOD, GOOD]
    texts[bad_one] = BAD
    groq = Scripted(two(*texts), two(GOOD, GOOD))
    response = await post(groq, wants(n=2))
    assert [c["message"]["content"] for c in response.json()["choices"]] == [GOOD, GOOD]
    assert groq.requests[1].messages[1].content == BAD


@pytest.mark.parametrize("stream", [False, True])
async def test_a_tool_call_is_not_checked(stream):
    call = ToolCallDelta(
        index=0,
        id="call_1",
        type="function",
        function=FunctionDelta(name="get_order", arguments='{"p": "[PHONE_1]"}'),
        extra_content={"google": {"thought_signature": "abc"}},
    )
    groq = Scripted([piece(calls=[call], finish="tool_calls")])
    body = wants(tools=[TOOL], stream=stream) | {"messages": [user(PHONE)]}
    response = await post(groq, body)
    if stream:
        first, last = chunks_of(response)
        assert last["choices"][0]["finish_reason"] == "tool_calls"
        [sent] = first["choices"][0]["delta"]["tool_calls"]
        assert sent["index"] == 0
    else:
        [sent] = response.json()["choices"][0]["message"]["tool_calls"]
    assert (sent["id"], sent["type"]) == ("call_1", "function")
    assert json.loads(sent["function"]["arguments"]) == {"p": PHONE}
    assert sent["extra_content"]["google"]["thought_signature"] == "abc"
    assert len(groq.requests) == 1


async def test_a_repair_may_not_call_tools():
    groq = Scripted(says(BAD), says(GOOD))
    await post(groq, wants(tools=[TOOL]))
    assert [req.tool_choice for req in groq.requests] == [None, "none"]


@pytest.mark.parametrize("bad", ["[1, 2]", "Hello", '{"a": Infinity}'])
async def test_json_object_has_to_be_an_object(bad):
    groq = Scripted(says(bad), says('```json\n{"a": 1}\n```'))
    wanted = {"response_format": {"type": "json_object"}}
    assert text_of(await post(groq, wants() | wanted)) == '{"a": 1}'
    assert len(groq.requests) == 2
    groq = Scripted(says(bad))
    assert text_of(await post(groq, wants() | {"response_format": {"type": "text"}})) == bad


BILLION = {f"d{n}": {"allOf": [{"$ref": f"#/$defs/d{n + 1}"}] * 2} for n in range(40)}


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "strin"},
        "text",
        None,
        {"pattern": "("},
        {"properties": {"a": {"$ref": "#/$defs/missing"}}},
        {"properties": {"a": {"$ref": "http://127.0.0.1:9/schema"}}},
        {"properties": {"a": {"$ref": "file:///etc/passwd"}}},
        {"title": "x", "$ref": "#/title"},
        {"$defs": {"a": {"$anchor": "a"}}, "allOf": [{"$ref": "#a"}] * 1000},
        {"$ref": "#"},
        {"$defs": BILLION | {"d40": {}}, "$ref": "#/$defs/d0"},
        {"patternProperties": {"^(a+)+$": {}}},
        {"description": "x" * 100_000},
    ],
    ids=lambda schema: str(schema)[:40],
)
async def test_a_schema_we_cannot_use_is_refused_before_anyone_is_asked(schema):
    groq = Scripted(says(GOOD))
    started = time.perf_counter()
    response = await post(groq, wants(schema))
    assert (response.status_code, response.json()["error"]["code"]) == (400, "invalid_request")
    assert "schema" in response.json()["error"]["message"]
    assert groq.requests == []
    assert time.perf_counter() - started < 3


DRAFT = "https://json-schema.org/draft/2020-12"


def check_of(schema) -> guard.JsonCheck:
    return guard.json_check(ChatRequest(**wants(schema)))


def test_an_evil_pattern_takes_no_time():
    """With Python's regular expressions, each of these would run for hours."""
    evil = {"type": "string", "pattern": "^(a+)+$"}
    behind_a_ref = {"$defs": {"x": {"$schema": f"{DRAFT}/schema", **evil}}, "$ref": "#/$defs/x"}
    started = time.perf_counter()
    for schema in (evil, behind_a_ref, {"$schema": f"{DRAFT}/schema", **evil}):
        check = check_of(schema)
        assert check._errors("a" * 50) == []
        assert "does not match" in check._errors("a" * 50 + "b")[0]
    assert time.perf_counter() - started < 1


def test_a_check_that_takes_too_long_is_given_up():
    """The definitions are only followed when the answer has the field."""
    schema = {"$defs": BILLION | {"d40": {}}, "properties": {"a": {"$ref": "#/$defs/d0"}}}
    check = check_of(schema)
    started = time.perf_counter()
    with pytest.raises(GatewayError, match="too complicated"):
        check._errors({"a": 1})
    assert time.perf_counter() - started < 1


def test_unique_items_are_checked_quickly():
    check = check_of({"uniqueItems": True})
    items = [{"id": number, "tags": ["a", "b"]} for number in range(20_000)]
    started = time.perf_counter()
    assert check._errors(items) == []
    assert "not all different" in check._errors([*items, {"tags": ["a", "b"], "id": 7}])[0]
    assert time.perf_counter() - started < 1
    assert check_of({"uniqueItems": False})._errors([1, 1]) == []


def test_what_the_check_understands():
    nested = {"$defs": {"item": {"type": "integer"}}, "items": {"$ref": "#/$defs/item"}}
    assert check_of(nested)._errors([1, 2]) == []
    assert check_of(nested)._errors([1, "2"]) == ["$[1]: '2' is not of type 'integer'"]
    assert check_of({"format": "date"})._errors("tomorrow") != []
    assert check_of({"format": "email"})._errors(EMAIL) == []
    # Zod writes look-aheads into the pattern of an e-mail address. Our engine does not know them.
    assert check_of({"pattern": "^(?!x).*$"})._errors("x") == []
    assert check_of(True)._errors("anything") == []
    assert (
        len(check_of({"items": {"type": "integer"}})._errors(["x"] * 50)) == 3
    )  # enough to repair


async def test_hanging_up_during_a_repair(monkeypatch):
    traces: asyncio.Queue = asyncio.Queue()
    monkeypatch.setattr(gateway.main, "emit", traces.put_nowait)
    groq = Scripted(says(BAD, 7), [say("abcdefgh"), 30])
    async with (
        running(make_app(make_router(groq))) as url,
        httpx.AsyncClient(base_url=url, headers=AUTH, trust_env=False) as caller,
    ):
        with suppress(httpx.ReadTimeout):
            await caller.post("/v1/chat/completions", json=wants(), timeout=0.5)
        trace = await asyncio.wait_for(traces.get(), 2)
    assert groq.closed == 2
    assert (trace.error_code, trace.repair_attempted) == ("client_disconnected", True)
    assert trace.tokens_out == 7 + 2  # the first answer, and what was written of the second
