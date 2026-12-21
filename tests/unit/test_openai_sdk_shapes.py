"""Our wire format, read by the real OpenAI SDK instead of by our own models."""

import httpx
import openai
import pytest
from fastapi import FastAPI
from fastapi.responses import StreamingResponse

from common.errors import GatewayError, install_error_handlers
from common.providers.base import new_tool_call_id
from common.schemas import (
    SSE_DONE,
    ChatChunk,
    ChatRequest,
    ChatResponse,
    Choice,
    ChunkChoice,
    Delta,
    FunctionCall,
    FunctionDelta,
    ResponseMessage,
    ToolCall,
    ToolCallDelta,
    Usage,
)

USAGE = Usage(prompt_tokens=3, completion_tokens=2, total_tokens=5)
CALL_ID = new_tool_call_id()
limited_calls: list[int] = []


def chunk(delta: Delta, finish: str | None = None) -> str:
    return ChatChunk(
        id="c", model="m", choices=[ChunkChoice(delta=delta, finish_reason=finish)]
    ).sse()


async def text_stream():
    yield chunk(Delta(role="assistant", content=""))
    yield chunk(Delta(content="hel"))
    yield chunk(Delta(content="lo"), "stop")
    yield ChatChunk(id="c", model="m", usage=USAGE).sse()
    yield SSE_DONE


async def tool_stream():
    first = ToolCallDelta(
        index=0, id=CALL_ID, type="function", function=FunctionDelta(name="f", arguments="")
    )
    yield chunk(Delta(role="assistant", tool_calls=[first]))
    for piece in ('{"a"', ":1}"):
        yield chunk(
            Delta(tool_calls=[ToolCallDelta(index=0, function=FunctionDelta(arguments=piece))])
        )
    yield chunk(Delta(), "tool_calls")
    yield SSE_DONE


async def broken_stream():
    yield chunk(Delta(content="hel"))
    yield GatewayError("provider_unavailable", "the stream broke").sse()


@pytest.fixture
async def client():
    app = FastAPI()
    install_error_handlers(app)

    @app.post("/v1/chat/completions")
    async def chat(req: ChatRequest):
        if req.stream:
            streams = {"text": text_stream, "tool": tool_stream, "broken": broken_stream}
            return StreamingResponse(streams[req.model](), media_type="text/event-stream")
        if req.model == "limited":
            limited_calls.append(1)
            raise GatewayError("rate_limit_exceeded", "3 requests per minute", {"retry-after": "1"})
        call = ToolCall(id=CALL_ID, function=FunctionCall(name="f", arguments="{}"))
        message = ResponseMessage(tool_calls=[call])
        return ChatResponse(
            id="r",
            model="m",
            choices=[Choice(message=message, finish_reason="tool_calls")],
            usage=USAGE,
        )

    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app))
    async with openai.AsyncOpenAI(
        api_key="fake", base_url="http://test/v1", http_client=http
    ) as sdk:
        yield sdk


ASK = {"messages": [{"role": "user", "content": "hi"}]}


async def test_plain_response_with_a_tool_call(client):
    response = await client.chat.completions.create(model="any", **ASK)
    assert response.choices[0].finish_reason == "tool_calls"
    assert response.choices[0].message.content is None
    assert response.choices[0].message.tool_calls[0].id == CALL_ID
    assert response.usage.total_tokens == 5


async def test_text_stream(client):
    chunks = [
        c async for c in await client.chat.completions.create(model="text", stream=True, **ASK)
    ]
    assert "".join(c.choices[0].delta.content or "" for c in chunks if c.choices) == "hello"
    assert chunks[-1].usage.total_tokens == 5


async def test_tool_stream(client):
    calls = [
        call
        async for c in await client.chat.completions.create(model="tool", stream=True, **ASK)
        for call in c.choices[0].delta.tool_calls or []
    ]
    assert (calls[0].id, calls[0].function.name) == (CALL_ID, "f")
    assert "".join(call.function.arguments for call in calls) == '{"a":1}'


async def test_error_inside_a_stream_raises(client):
    with pytest.raises(openai.APIError, match="the stream broke"):
        async for _ in await client.chat.completions.create(model="broken", stream=True, **ASK):
            pass


async def test_the_sdk_does_not_retry_our_429s_behind_the_callers_back(client):
    limited_calls.clear()
    with pytest.raises(openai.RateLimitError) as caught:
        await client.chat.completions.create(model="limited", **ASK)
    assert caught.value.code == "rate_limit_exceeded"
    assert len(limited_calls) == 1
