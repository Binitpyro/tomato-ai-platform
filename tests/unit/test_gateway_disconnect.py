"""Callers that hang up, over real sockets.

An in-process client cannot show this: it has no connection that could close.
"""

import asyncio
import json
import random
import socket
from contextlib import asynccontextmanager, suppress

import httpx
import pytest
import uvicorn
from starlette.datastructures import Headers
from starlette.requests import ClientDisconnect
from test_gateway_fakes import (
    AUTH,
    HELLO,
    KEY_ROW,
    FakeAdapter,
    make_app,
    make_router,
    model,
    redis_away,
    say,
)

import gateway.main
import gateway.stream
from common.config import Settings
from common.schemas import ChatRequest
from common.trace import new_trace
from gateway.auth import Caller
from gateway.main import unless_disconnected
from gateway.providers import create_adapters
from gateway.router import Call, Router

CHUNK = {"choices": [{"index": 0, "delta": {"content": "hello"}, "finish_reason": None}]}
EVENT = f"data: {json.dumps(CHUNK)}\n\n".encode()
HEAD = b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\nconnection: close\r\n\r\n"


class Upstream:
    """A provider that sends one chunk and then nothing more. It notices when we hang up."""

    def __init__(self) -> None:
        self.asked = asyncio.Event()  # a request arrived
        self.may_answer = asyncio.Event()  # the test allows the first chunk
        self.closed = asyncio.Event()  # the gateway closed the connection

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = await reader.readuntil(b"\r\n\r\n")
        length = int(head.lower().split(b"content-length: ")[1].split(b"\r\n")[0])
        await reader.readexactly(length)
        self.asked.set()
        gone = asyncio.create_task(reader.read())  # returns when the other side closes
        allowed = asyncio.create_task(self.may_answer.wait())
        await asyncio.wait({gone, allowed}, return_when=asyncio.FIRST_COMPLETED)
        if not gone.done():
            writer.write(HEAD + EVENT)
        await gone
        allowed.cancel()
        self.closed.set()
        writer.close()


@asynccontextmanager
async def running(app):
    """The app behind a real web server, on a free port."""
    # Listening already, so a caller that connects before the server is up just waits a moment.
    listener = socket.create_server(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="error"))
    task = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        yield f"http://127.0.0.1:{listener.getsockname()[1]}"
    finally:
        server.should_exit = True
        await task


@pytest.fixture
async def stack(monkeypatch):
    """A caller, a gateway and a provider, connected by real sockets."""
    traces: asyncio.Queue = asyncio.Queue()
    monkeypatch.setattr(gateway.main, "emit", traces.put_nowait)
    upstream = Upstream()
    async with await asyncio.start_server(upstream.serve, "127.0.0.1", 0) as provider:
        port = provider.sockets[0].getsockname()[1]
        settings = Settings(nvidia_api_key="fake", nvidia_base_url=f"http://127.0.0.1:{port}/v1")
        one = model("nvidia/one")
        adapters = create_adapters(settings, [one])
        async with (
            running(make_app(Router({one.id: one}, adapters, redis_away()))) as url,
            httpx.AsyncClient(base_url=url, headers=AUTH, trust_env=False, timeout=5) as caller,
        ):
            yield caller, upstream, traces
        await adapters["nvidia"].aclose()


async def only(traces: asyncio.Queue):
    trace = await asyncio.wait_for(traces.get(), 2)
    await asyncio.sleep(0.05)
    assert traces.empty()  # one request, one trace
    return trace


async def test_hanging_up_during_a_stream_closes_the_provider_connection(stack):
    caller, upstream, traces = stack
    upstream.may_answer.set()
    body = {"messages": HELLO, "stream": True}
    async with caller.stream("POST", "/v1/chat/completions", json=body) as response:
        # The first chunk is here although the provider is not done, so nothing buffers.
        first = await anext(response.aiter_lines())
        assert json.loads(first.removeprefix("data: "))["model"] == "nvidia/one"
        assert not upstream.closed.is_set()
    await asyncio.wait_for(upstream.closed.wait(), 2)

    trace = await only(traces)
    assert (trace.status, trace.error_code) == ("partial", "client_disconnected")
    # The provider bills what it wrote, so the trace has a count for it too.
    assert trace.tokens_out == 2 and trace.usage_estimated


@pytest.mark.parametrize("stream", [True, False])
async def test_hanging_up_while_waiting_closes_the_provider_connection(stack, stream):
    caller, upstream, traces = stack
    body = {"messages": HELLO, "stream": stream}
    request = asyncio.create_task(caller.post("/v1/chat/completions", json=body))
    await asyncio.wait_for(upstream.asked.wait(), 2)
    assert not upstream.closed.is_set()
    request.cancel()
    await asyncio.wait_for(upstream.closed.wait(), 2)

    trace = await only(traces)
    assert (trace.status, trace.http_status) == ("error", 499)
    assert trace.error_code == "client_disconnected"
    assert [attempt.outcome for attempt in trace.attempts] == ["cancelled"]


async def test_no_header_is_sent_before_the_provider_answers(stack):
    """Once a 200 is out, a failure could not become a 429 or 502 any more (R12)."""
    caller, upstream, _ = stack
    request = caller.build_request(
        "POST", "/v1/chat/completions", json={"messages": HELLO, "stream": True}
    )
    sending = asyncio.create_task(caller.send(request, stream=True))  # done when headers arrive
    await asyncio.wait_for(upstream.asked.wait(), 2)
    await asyncio.sleep(0.2)
    assert not sending.done()
    upstream.may_answer.set()
    response = await asyncio.wait_for(sending, 2)
    assert response.status_code == 200
    await response.aclose()


# ---------------------------------------------------------------- the connections to a provider


ANSWER = (
    b'data: {"choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n'
    b"data: [DONE]\n\n"
)
CHUNKED = (
    b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\ntransfer-encoding: chunked\r\n\r\n"
    b"%x\r\n%b\r\n0\r\n\r\n" % (len(ANSWER), ANSWER)
)


@pytest.fixture
async def keep_alive():
    """A router whose provider answers after 10 ms and keeps its connections open."""
    opened = []

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        opened.append(writer)
        with suppress(asyncio.IncompleteReadError, ConnectionError):
            while head := await reader.readuntil(b"\r\n\r\n"):
                length = int(head.lower().split(b"content-length: ")[1].split(b"\r\n")[0])
                await reader.readexactly(length)
                await asyncio.sleep(0.01)
                writer.write(CHUNKED)
        writer.close()

    async with await asyncio.start_server(serve, "127.0.0.1", 0) as provider:
        port = provider.sockets[0].getsockname()[1]
        settings = Settings(nvidia_api_key="fake", nvidia_base_url=f"http://127.0.0.1:{port}/v1")
        one = model("nvidia/one")
        adapters = create_adapters(settings, [one])
        yield (
            Router({one.id: one}, adapters, redis_away()),
            adapters["nvidia"]._client._transport._pool,
            opened,
        )
        await adapters["nvidia"].aclose()


def new_call() -> Call:
    return Call(ChatRequest(messages=HELLO), Caller(**KEY_ROW), Headers(), new_trace())


async def test_the_next_request_uses_the_same_connection(keep_alive):
    router, _, opened = keep_alive
    for _ in range(3):
        await router.answer(new_call(), whole=True)
    assert len(opened) == 1


class Impatient:
    """The part of a request that unless_disconnected() needs. Hangs up at a random moment."""

    async def receive(self) -> dict[str, str]:
        await asyncio.sleep(random.random() * 0.03)
        return {"type": "http.disconnect"}


async def test_callers_who_hang_up_never_leave_a_connection_blocked(keep_alive):
    router, pool, _ = keep_alive

    async def ask() -> None:
        with suppress(ClientDisconnect):
            await unless_disconnected(Impatient(), router.answer(new_call(), whole=True))

    for _ in range(120):
        await asyncio.gather(*(ask() for _ in range(5)))
    await asyncio.sleep(0.1)
    assert [str(c) for c in pool.connections if not c.is_idle()] == []


async def test_a_caller_who_stops_reading_is_dropped_at_the_limit(monkeypatch):
    monkeypatch.setattr(gateway.stream, "TOTAL_TIMEOUT_S", -4.5)  # 0.5 s, as 5 s are added
    traces: asyncio.Queue = asyncio.Queue()
    monkeypatch.setattr(gateway.main, "emit", traces.put_nowait)
    groq = FakeAdapter("groq", *[say("word " * 2000)] * 2000)
    async with running(make_app(make_router(groq))) as url:
        _, writer = await asyncio.open_connection("127.0.0.1", int(url.rsplit(":")[-1]))
        body = json.dumps({"messages": HELLO, "stream": True})
        head = f"POST /v1/chat/completions HTTP/1.1\r\nhost: x\r\ncontent-length: {len(body)}"
        writer.write(f"{head}\r\nauthorization: {AUTH['authorization']}\r\n\r\n{body}".encode())
        trace = await asyncio.wait_for(traces.get(), 5)  # and nothing was read
        assert (trace.status, groq.closed) == ("partial", 1)
        writer.close()
