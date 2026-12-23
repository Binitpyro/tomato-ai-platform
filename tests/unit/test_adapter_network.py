"""The adapter over real connections: what arrives together, and what goes wrong on the way."""

import asyncio
import json
import socket
from contextlib import asynccontextmanager

import pytest
from test_gateway_fakes import model

from common.providers.base import FailureKind, ProviderError
from common.schemas import ChatRequest
from gateway.providers import PROVIDERS, openai_wire
from gateway.stream import ProviderAnswer

ASK = ChatRequest(model="m", messages=[{"role": "user", "content": "hi"}])
HEAD = b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\ntransfer-encoding: chunked\r\n\r\n"
DONE, END = b"data: [DONE]\n\n", b"0\r\n\r\n"


def event(delta: dict, finish: str | None = None, index: int = 0) -> bytes:
    choices = [{"index": index, "delta": delta, "finish_reason": finish}]
    return f"data: {json.dumps({'choices': choices})}\n\n".encode()


def text(words: str, index: int = 0) -> bytes:
    return event({"content": words}, index=index)


def packed(*events: bytes) -> bytes:
    """Each event as an HTTP chunk of its own, as the providers send them."""
    return b"".join(b"%x\r\n%b\r\n" % (len(e), e) for e in events)


@asynccontextmanager
async def provider(*packets: bytes):
    """An adapter for a server that sends these packets, 50 ms apart, and then hangs up."""

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readuntil(b"\r\n\r\n")
        for packet in packets:
            writer.write(packet)
            await writer.drain()
            await asyncio.sleep(0.05)
        writer.close()

    async with await asyncio.start_server(serve, "127.0.0.1", 0) as server:
        url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1"
        adapter = PROVIDERS["groq"]("groq", url, "fake", ["m"])
        yield adapter
        await adapter.aclose()


async def receive(*packets: bytes) -> tuple[list, ProviderError | None]:
    """(text, tool calls, finish reason) of every chunk, and the error at the end, if any."""
    got = []
    async with provider(*packets) as adapter:
        try:
            async for chunk in adapter.stream(ASK):
                for choice in chunk.choices:
                    delta = choice.delta
                    calls = [c.function.arguments for c in delta.tool_calls or []]
                    got.append((delta.content, calls, choice.finish_reason))
        except ProviderError as exc:
            return got, exc
    return got, None


async def test_words_that_arrive_together_leave_together():
    got, error = await receive(
        HEAD + packed(text("One")),  # the first one has the role as well, so it stays alone
        packed(text(" two"), text(" three"), text(" four")),
        packed(text(" five")),
        packed(event({}, "stop"), DONE) + END,
    )
    assert error is None
    assert [words for words, _, _ in got] == ["One", " two three four", " five", None]
    assert got[-1][2] == "stop"


async def test_only_neighbouring_text_of_the_same_choice_is_joined():
    def call(arguments: str, **more) -> bytes:
        return event({"tool_calls": [{"index": 0, "function": {"arguments": arguments, **more}}]})

    got, error = await receive(
        HEAD
        + packed(text("a"), text("b"), text("c"), text("x", index=1), text("y", index=1), text("d"))
        + packed(call("", name="f"), call('{"a"'), call(":1}"), text("e"), text("f"))
        + packed(event({}, "stop", index=1), event({}, "tool_calls"), DONE)
        + END,
    )
    assert error is None
    assert [words for words, _, _ in got if words] == ["a", "bc", "x", "y", "d", "ef"]
    assert "".join(part for _, calls, _ in got for part in calls) == '{"a":1}'
    assert [finish for _, _, finish in got if finish] == ["stop", "tool_calls"]


async def test_text_before_an_error_in_the_same_packet_is_not_lost():
    broken = b'data: {"error": {"message": "overloaded", "code": 503}}\n\n'
    got, error = await receive(HEAD + packed(text("One"), text(" two"), text(" three"), broken))
    assert [words for words, _, _ in got] == ["One", " two three"]
    assert (error.kind, error.status) == (FailureKind.RETRYABLE, 503)


@pytest.mark.parametrize(
    ("packets", "before"),
    [
        ([], ""),
        ([b"this is not HTTP\r\n\r\n"], ""),
        ([b"HTTP/1.1 200 OK\r\ncontent-le"], ""),
        ([HEAD], ""),
        ([HEAD + packed(text("One"))], "One"),
    ],
    ids=["no-answer", "garbage", "half-a-head", "no-body", "dropped"],
)
async def test_a_broken_connection_lets_another_provider_try(packets, before):
    got, error = await receive(*packets)
    assert "".join(words for words, _, _ in got) == before
    assert error.kind is FailureKind.RETRYABLE


async def test_a_stream_that_turns_into_garbage_ends_at_the_limit_for_silence():
    """aiohttp closes such a connection, but does not wake up who waits for it. Our limit does."""
    slow = model("groq/m", first_byte_timeout_s=0.5)
    async with provider(HEAD + packed(text("One")), b"zz\r\nnot a length\r\n") as adapter:
        deadline = asyncio.get_running_loop().time() + 10
        answer = ProviderAnswer(adapter.stream(ASK), slow, ASK, deadline)
        with pytest.raises(ProviderError) as failure:
            async with asyncio.timeout(5):
                await answer.read_to_end()
        await answer.aclose()
    assert (failure.value.kind, answer.whole.text) == (FailureKind.TIMEOUT, "One")
    assert answer.provider_failed  # so the breaker counts it


async def test_nobody_listens():
    with socket.create_server(("127.0.0.1", 0)) as free:
        port = free.getsockname()[1]
    adapter = PROVIDERS["groq"]("groq", f"http://127.0.0.1:{port}/v1", "fake", ["m"])
    with pytest.raises(ProviderError) as failure:
        await adapter.complete(ASK)
    await adapter.aclose()
    assert failure.value.kind in (FailureKind.RETRYABLE, FailureKind.TIMEOUT)  # Windows waits 2 s


async def test_a_provider_that_accepts_nobody_is_given_up(monkeypatch):
    monkeypatch.setattr(openai_wire, "CONNECT_TIMEOUT_S", 0.3)
    # An address reserved for documentation: nothing ever answers there.
    adapter = PROVIDERS["groq"]("groq", "http://192.0.2.1/v1", "fake", ["m"])
    with pytest.raises(ProviderError) as failure:
        async with asyncio.timeout(5):
            await adapter.complete(ASK)
    await adapter.aclose()
    assert failure.value.kind in (FailureKind.TIMEOUT, FailureKind.RETRYABLE)
