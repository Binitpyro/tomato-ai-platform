"""What the adapters make of the providers' answers.

The chunks are shortened copies of what scripts/probe_providers.py measured on 22 Dec 2026.
"""

import json

import httpx
import pytest
import respx

from common.providers.base import FailureKind, ProviderError
from common.schemas import ChatChunk, ChatRequest, Usage
from gateway.providers import PROVIDERS

URL = "https://upstream.test/v1"
KEY = "fake-key-123"
PROMPT = "a very private question"
ASK = ChatRequest(model="m", messages=[{"role": "user", "content": PROMPT}])


def chunk(delta: dict, finish: str | None = None, **more) -> dict:
    return {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}], **more}


def call(arguments: str, name: str | None = None, **more) -> dict:
    function = {"name": name, "arguments": arguments} if name else {"arguments": arguments}
    return {"function": function, **more}


def usage(prompt: int, completion: int) -> dict:
    total = prompt + completion
    return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": total}


def sse(*events: dict | str, status: int = 200) -> httpx.Response:
    """A stream. A string goes in as it is, so a test can send comments and nonsense."""
    lines = [e if isinstance(e, str) else f"data: {json.dumps(e)}" for e in events]
    body = "".join(f"{line}\n\n" for line in lines).encode()
    return httpx.Response(status, headers={"content-type": "text/event-stream"}, content=body)


DONE = "data: [DONE]"


async def receive(
    provider: str, reply: httpx.Response | Exception, req: ChatRequest = ASK
) -> tuple[list[ChatChunk], ProviderError | None]:
    """Everything the adapter yields for this reply, and the error it ends with, if any."""
    adapter = PROVIDERS[provider](provider, URL, KEY, ["m"])
    chunks: list[ChatChunk] = []
    with respx.mock:
        route = respx.post(f"{URL}/chat/completions")
        if isinstance(reply, Exception):
            route.mock(side_effect=reply)
        else:
            route.mock(return_value=reply)
        try:
            async for received in adapter.stream(req):
                chunks.append(received)
        except ProviderError as exc:
            return chunks, exc
        finally:
            await adapter.aclose()
    return chunks, None


def text_of(chunks: list[ChatChunk]) -> str:
    return "".join(c.choices[0].delta.content or "" for c in chunks if c.choices)


def finishes(chunks: list[ChatChunk]) -> list[str]:
    return [c.choices[0].finish_reason for c in chunks if c.choices and c.choices[0].finish_reason]


def tool_deltas(chunks: list[ChatChunk]) -> list:
    return [d for c in chunks if c.choices for d in c.choices[0].delta.tool_calls or []]


# ---------------------------------------------------------------- one test per measured habit


async def test_groq_usage_comes_twice_and_reasoning_is_dropped():
    counts = usage(79, 44)
    chunks, error = await receive(
        "groq",
        sse(
            chunk({"role": "assistant", "content": ""}, x_groq={"id": "req_1"}),
            chunk({"reasoning": "Need", "channel": "analysis"}),
            chunk({"content": "1, "}),
            chunk({"content": "2"}),
            chunk({}, "stop", x_groq={"usage": counts}, usage=counts),
            {"choices": [], "usage": counts},
            DONE,
        ),
    )
    assert error is None
    assert text_of(chunks) == "1, 2"
    assert finishes(chunks) == ["stop"]
    # The role once, on the first chunk that carries something.
    assert [c.choices[0].delta.role for c in chunks[:-1]] == ["assistant", None, None]
    # Usage once, at the very end, without choices.
    assert [c.usage for c in chunks[:-1]] == [None, None, None]
    assert chunks[-1].choices == []
    assert chunks[-1].usage == Usage(prompt_tokens=79, completion_tokens=44, total_tokens=123)
    assert len({c.id for c in chunks}) == 1
    assert "reasoning" not in "".join(c.sse() for c in chunks)


async def test_groq_uses_up_a_small_limit_by_reasoning():
    """The adapter reports what came: no text. The router decides that this is a failure."""
    chunks, error = await receive(
        "groq",
        sse(
            chunk({"role": "assistant", "content": ""}),
            chunk({"reasoning": "We need to", "channel": "analysis"}),
            chunk({}, "length", usage=usage(79, 10)),
            DONE,
        ),
    )
    assert error is None
    assert text_of(chunks) == ""
    assert finishes(chunks) == ["length"]
    assert chunks[-1].usage.completion_tokens == 10


async def test_gemini_repeats_usage_and_only_the_last_counts():
    chunks, error = await receive(
        "gemini",
        sse(
            chunk({"content": "1, 2", "role": "assistant"}, usage=usage(9, 4)),
            chunk({"content": ", 3", "role": "assistant"}, usage=usage(9, 20)),
            chunk(
                {"extra_content": {"google": {"thought_signature": "Eq"}}, "role": "assistant"},
                "stop",
                usage=usage(9, 25),
            ),
            DONE,
        ),
    )
    assert error is None
    assert text_of(chunks) == "1, 2, 3"
    assert [c.usage.completion_tokens for c in chunks if c.usage] == [25]


async def test_gemini_tool_calls_have_no_number_and_the_wrong_finish_reason():
    signature = {"google": {"thought_signature": "EqQBCq"}}
    first = call('{"id":1}', "get_order", id="call_128", type="function", extra_content=signature)
    second = call('{"id":2}', "get_order", id="call_129", type="function")
    chunks, error = await receive(
        "gemini",
        sse(
            chunk({"role": "assistant", "tool_calls": [first, second]}, usage=usage(72, 28)),
            chunk({"role": "assistant"}, "stop", usage=usage(72, 28)),
            DONE,
        ),
    )
    assert error is None
    one, two = tool_deltas(chunks)
    assert (one.index, two.index) == (0, 1)
    assert (one.function.arguments, two.function.arguments) == ('{"id":1}', '{"id":2}')
    # Our own ids, never the provider's, so the conversation can move to another provider.
    assert one.id.startswith("call_") and one.id not in ("call_128", two.id)
    # The signature survives, because Gemini wants it back on the next turn.
    assert one.model_dump()["extra_content"] == signature
    assert "extra_content" not in two.model_dump()
    assert finishes(chunks) == ["tool_calls"]


async def test_calls_without_number_or_id_are_told_apart_by_their_name():
    chunks, _ = await receive(
        "gemini",
        sse(
            chunk({"tool_calls": [call('{"a"', "f")]}),
            chunk({"tool_calls": [call(":1}")]}),
            chunk({"tool_calls": [call("{}", "g")]}, "stop"),
        ),
    )
    assert [d.index for d in tool_deltas(chunks)] == [0, 0, 1]


async def test_nvidia_splits_arguments_and_puts_usage_next_to_content():
    first = call("", "get_order", index=0, id="chatcmpl-tool-b7", type="function")
    chunks, error = await receive(
        "nvidia",
        sse(
            chunk({"tool_calls": [first], "role": "assistant"}),
            chunk({"tool_calls": [call('{"id": "', index=0)]}),
            chunk({"tool_calls": [call('T"}', index=0)]}, usage=usage(191, 36)),
            chunk({}, "tool_calls", usage=usage(191, 36)),
            DONE,
        ),
    )
    assert error is None
    deltas = tool_deltas(chunks)
    assert "".join(d.function.arguments for d in deltas) == '{"id": "T"}'
    # Only the first delta of a call has an id, a type and a name.
    assert (deltas[0].type, deltas[0].function.name) == ("function", "get_order")
    assert [(d.id, d.type, d.function.name) for d in deltas[1:]] == [(None, None, None)] * 2
    assert chunks[-1].usage.total_tokens == 227


async def test_openrouter_sends_comments_and_finishes_twice():
    chunks, error = await receive(
        "openrouter",
        sse(
            ": OPENROUTER PROCESSING",
            chunk({"content": "1", "role": "assistant"}),
            chunk({"content": "", "role": "assistant"}, "stop"),
            chunk({"content": "", "role": "assistant"}, "stop", usage=usage(24, 27)),
            DONE,
        ),
    )
    assert error is None
    assert text_of(chunks) == "1"
    assert finishes(chunks) == ["stop"]
    assert chunks[-1].usage.total_tokens == 51


async def test_an_answer_in_one_piece_is_read_like_a_stream():
    """Groq cannot stream JSON output, so the adapter asks for it in one piece."""
    message = {"role": "assistant", "content": '{"a": 1}', "reasoning": "We need JSON"}
    body = {"choices": [{"index": 0, "message": message, "finish_reason": "stop"}]}
    chunks, error = await receive("groq", httpx.Response(200, json={**body, "usage": usage(3, 5)}))
    assert error is None
    assert text_of(chunks) == '{"a": 1}'
    assert finishes(chunks) == ["stop"]
    assert chunks[-1].usage.total_tokens == 8


async def test_no_usage_stays_unknown():
    chunks, error = await receive("nvidia", sse(chunk({"content": "hi"}, "stop"), DONE))
    assert error is None
    assert all(c.usage is None for c in chunks)


async def test_a_line_separator_inside_the_text_does_not_break_the_stream():
    """U+2028 is legal inside JSON, but httpx's own aiter_lines() would split the line there."""
    text = "one\u2028two"
    line = f"data: {json.dumps(chunk({'content': text}, 'stop'), ensure_ascii=False)}"
    chunks, error = await receive("nvidia", sse(line, DONE))
    assert error is None
    assert text_of(chunks) == text


class InPieces(httpx.AsyncByteStream):
    """The same bytes, cut at places that respect neither lines nor characters."""

    def __init__(self, body: bytes) -> None:
        self.body = body

    async def __aiter__(self):
        for start in range(0, len(self.body), 7):
            yield self.body[start : start + 7]


async def test_the_network_may_cut_the_stream_anywhere():
    text = "ऑर्डर ₹50"
    line = f"data: {json.dumps(chunk({'content': text}, 'stop'), ensure_ascii=False)}\n\n"
    headers = {"content-type": "text/event-stream"}
    whole = (line + DONE + "\n\n").encode()
    chunks, error = await receive(
        "nvidia", httpx.Response(200, headers=headers, stream=InPieces(whole))
    )
    assert error is None
    assert text_of(chunks) == text


async def test_two_choices_are_kept_apart():
    both = [
        {"index": 0, "delta": {"content": "a"}, "finish_reason": "stop"},
        {"index": 1, "delta": {"content": "b"}, "finish_reason": "length"},
    ]
    chunks, error = await receive("nvidia", sse({"choices": both}, DONE))
    assert error is None
    seen = [(c.index, c.delta.content, c.finish_reason) for c in chunks[0].choices]
    assert seen == [(0, "a", "stop"), (1, "b", "length")]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("stop", "stop"),
        ("STOP", "stop"),
        ("length", "length"),
        ("max_tokens", "length"),
        ("content_filter", "content_filter"),
        ("content_filter: SAFETY", "content_filter"),
        ("tool_calls", "stop"),  # it says so, but no call ever came
        ("something_new", "stop"),
    ],
)
async def test_finish_reasons_become_one_of_openais_four(raw, expected):
    chunks, _ = await receive("gemini", sse(chunk({"content": "x"}, raw), DONE))
    assert finishes(chunks) == [expected]


async def test_complete_puts_the_same_answer_together():
    adapter = PROVIDERS["nvidia"]("nvidia", URL, KEY, ["m"])
    first = call("", "f", index=0, id="x", type="function")
    reply = sse(
        chunk({"tool_calls": [first]}),
        chunk({"tool_calls": [call('{"a":1}', index=0)]}),
        chunk({}, "tool_calls", usage=usage(3, 4)),
        DONE,
    )
    with respx.mock:
        respx.post(f"{URL}/chat/completions").mock(return_value=reply)
        response = await adapter.complete(ASK)
    await adapter.aclose()
    message = response.choices[0].message
    assert message.content is None
    assert message.tool_calls[0].function.arguments == '{"a":1}'
    assert response.choices[0].finish_reason == "tool_calls"
    assert response.usage.total_tokens == 7


# ---------------------------------------------------------------- failures


class CutStream(httpx.AsyncByteStream):
    """Sends one chunk, then the connection drops."""

    async def __aiter__(self):
        yield f"data: {json.dumps(chunk({'content': 'hel'}))}\n\n".encode()
        raise httpx.RemoteProtocolError("peer closed connection")


@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=CutStream()),
        sse(chunk({"content": "hel"})),  # closed politely, but without a finish reason
        sse(chunk({"content": "hel"}), DONE),
    ],
    ids=["dropped", "closed", "done-without-finish"],
)
async def test_a_cut_stream_is_an_error_after_what_did_arrive(reply):
    chunks, error = await receive("nvidia", reply)
    assert text_of(chunks) == "hel"
    assert error.kind is FailureKind.RETRYABLE


@pytest.mark.parametrize(
    ("error_field", "kind"),
    [
        ({"code": 429, "message": "Rate limit exceeded"}, FailureKind.RATE_LIMITED),
        ({"code": 502, "message": "Provider disconnected"}, FailureKind.RETRYABLE),
        ({"code": "server_error", "message": "?"}, FailureKind.RETRYABLE),
        ({"code": 0, "message": "?"}, FailureKind.RETRYABLE),
        ("just text", FailureKind.RETRYABLE),
    ],
)
async def test_an_error_chunk_after_the_200(error_field, kind):
    broken = chunk({"content": ""}, "error", error=error_field)
    chunks, error = await receive("openrouter", sse(chunk({"content": "hel"}), broken))
    assert text_of(chunks) == "hel"
    assert error.kind is kind


async def test_finish_reason_error_without_details_is_an_error_too():
    _, error = await receive("openrouter", sse(chunk({"content": "x"}), chunk({}, "error"), DONE))
    assert error.kind is FailureKind.RETRYABLE


async def test_the_message_names_the_most_exact_reason():
    refusal = {"error": {"type": "invalid_request_error", "code": "context_length_exceeded"}}
    _, error = await receive("groq", httpx.Response(400, json=refusal))
    assert error.message == "HTTP 400 (context_length_exceeded)"


async def test_an_error_event_from_groq_carries_its_own_status():
    failed = {"error": {"message": "...", "code": "tool_use_failed", "status_code": 400}}
    _, error = await receive("groq", sse("event: error", failed))
    assert error.kind is FailureKind.UNAVAILABLE


@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(200, text="<html>Bad gateway</html>"),
        httpx.Response(200, json=[]),
        httpx.Response(200, json={"choices": "?"}),
        sse("data: {not json"),
        sse({"choices": [{"delta": {"content": 5}}]}),
    ],
)
async def test_nonsense_is_an_error_the_router_understands(reply):
    _, error = await receive("nvidia", reply)
    assert error.kind is FailureKind.RETRYABLE


@pytest.mark.parametrize(
    "event",
    [chunk({}, "MALFORMED_FUNCTION_CALL"), chunk({"tool_calls": [call("{}", index=0)]})],
    ids=["finish-reason", "call-without-a-name"],
)
async def test_a_garbled_tool_call_lets_another_provider_try(event):
    _, error = await receive("gemini", sse(event, DONE))
    assert error.kind is FailureKind.UNAVAILABLE


@pytest.mark.parametrize(
    ("exception", "kind"),
    [
        (httpx.ConnectTimeout("x"), FailureKind.TIMEOUT),
        (httpx.ReadTimeout("x"), FailureKind.TIMEOUT),
        (httpx.ConnectError("x"), FailureKind.RETRYABLE),
        (httpx.ReadError("x"), FailureKind.RETRYABLE),
    ],
)
async def test_network_problems(exception, kind):
    _, error = await receive("groq", exception)
    assert error.kind is kind


@pytest.mark.parametrize(
    ("provider", "status", "body", "kind"),
    [
        ("groq", 429, {}, FailureKind.RATE_LIMITED),
        ("groq", 503, {}, FailureKind.RETRYABLE),
        ("groq", 401, {}, FailureKind.UNAVAILABLE),
        ("groq", 413, {}, FailureKind.UNAVAILABLE),
        ("groq", 400, {"error": {"type": "invalid_request_error"}}, FailureKind.CLIENT_ERROR),
        # A 4xx that is not the caller's fault.
        ("groq", 422, {}, FailureKind.UNAVAILABLE),
        ("nvidia", 422, {}, FailureKind.CLIENT_ERROR),
        ("groq", 400, {"error": {"code": "tool_use_failed"}}, FailureKind.UNAVAILABLE),
        ("groq", 400, {"error": {"code": "model_decommissioned"}}, FailureKind.UNAVAILABLE),
        (
            "groq",
            400,
            {"error": {"type": "invalid_request_error", "failed_generation": "{..."}},
            FailureKind.UNAVAILABLE,
        ),
        ("gemini", 400, [{"error": {"status": "FAILED_PRECONDITION"}}], FailureKind.UNAVAILABLE),
        (
            "cloudflare",
            400,
            {"errors": [{"message": "AiError: Bad input"}]},
            FailureKind.UNAVAILABLE,
        ),
        ("cloudflare", 429, {"errors": [{"code": 3036}]}, FailureKind.RATE_LIMITED),
        ("gemini", 400, [{"error": {"status": "INVALID_ARGUMENT"}}], FailureKind.CLIENT_ERROR),
    ],
)
async def test_what_a_refusal_means(provider, status, body, kind):
    _, error = await receive(provider, httpx.Response(status, json=body))
    assert (error.kind, error.status) == (kind, status)


@pytest.mark.parametrize(
    ("headers", "body", "seconds"),
    [
        ({"retry-after": "7"}, {}, 7),
        ({"retry-after": "2.5"}, {}, 2.5),
        ({"retry-after": "Wed, 23 Dec 2026 07:28:00 GMT"}, {}, None),
        ({}, [{"error": {"details": [{"retryDelay": "12s"}]}}], 12),
        ({}, {"error": {"code": 429}}, None),
    ],
)
async def test_how_long_a_429_asks_us_to_wait(headers, body, seconds):
    _, error = await receive("gemini", httpx.Response(429, headers=headers, json=body))
    assert error.retry_after_s == seconds


@pytest.mark.parametrize("in_stream", [False, True])
async def test_error_messages_never_repeat_the_key_or_the_prompt(in_stream):
    message = f"Incorrect API key {KEY} for: {PROMPT}"
    body = {"error": {"message": message, "code": 400, "type": "invalid_request_error"}}
    reply = sse(body) if in_stream else httpx.Response(400, json=body)
    _, error = await receive("nvidia", reply)
    assert error.message == "HTTP 400 (invalid_request_error)"
    assert KEY not in str(error) and PROMPT not in str(error)
    assert error.__cause__ is None


async def test_without_parallel_calls_only_the_first_call_is_passed_on():
    """Gemini does not know the field, so it may call twice although the caller asked it not to."""
    both = [call("{}", "refund", id="a"), call("{}", "refund", id="b")]
    ask = ASK.model_copy(update={"parallel_tool_calls": False})
    reply = sse(chunk({"tool_calls": both}, "stop"), DONE)
    chunks, error = await receive("gemini", reply, ask)
    assert error is None
    assert len(tool_deltas(chunks)) == 1
    assert finishes(chunks) == ["tool_calls"]


async def test_half_an_emoji_can_still_be_written_out():
    chunks, error = await receive("nvidia", sse(chunk({"content": "hi \ud83d"}, "stop"), DONE))
    assert error is None
    assert chunks[0].sse() and text_of(chunks) == "hi ?"


async def test_a_connection_that_drops_after_the_end_does_not_cost_the_answer():
    async def body():
        yield f"data: {json.dumps(chunk({'content': 'hello'}, 'stop'))}\n\n{DONE}\n\n".encode()
        raise httpx.RemoteProtocolError("closed without the last empty chunk")

    reply = httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body())
    chunks, error = await receive("nvidia", reply)
    assert (text_of(chunks), error) == ("hello", None)
